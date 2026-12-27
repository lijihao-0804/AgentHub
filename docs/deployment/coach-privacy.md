# Coach privacy and revocation

This document describes the AgentHub (AH) contract and required InterviewForge
(IF) controls. It does not establish a provider retention period.

## Who can supply learning data

IF owns login, learning records, consent, official messages, quota and action
execution. On each request and retry, check the current login, conversation owner
and permission for the requested records. Only an explicit request for personal
review, progress, profile, project practice or the due queue permits a server-side projection of that user's
necessary fields. Text, attachments, model output and browser-supplied IDs cannot
grant access. A study mode alone is insufficient. Omit unavailable material.
Keep the legacy public hint flow separate.

Only the IF backend calls `127.0.0.1:18084/api/v1/coach/conversations/{conversation_id}`.
Use `Authorization: Bearer <IF_COACH_TOKEN>` and the persisted random subject UUID
in `X-Coach-Subject`. IF assigns the conversation UUID and stable per-request
32-character lowercase hex `client_token`. AH uses `AGENTHUB_COACH_TOKEN` with
the same service credential. Use a separate server-side signing value shared with
`AGENTHUB_COACH_LEARNING_KEY` for learning claims. `learning_key` below
denotes that value, unavailable to the browser. Keep the [route boundary](../../apps/api/coach_boundary.py)
enabled. A compromised signer can assert other subjects. AH cannot infer consent
from a valid signature.

## Optional learning_context on POST turns/stream

Require exactly `subject_id`, `conversation_id`, `client_token`, `issued_at`,
`expires_at`, `facts` and `signature`. Both IDs are canonical lowercase UUID
strings. Match header, path and outer turn token respectively. Use integer UTC
epoch seconds. Require `0 < expires_at - issued_at <= 90`, `issued_at <= now + 5`
and `now < expires_at`. Synchronize clocks. There is no expiry grace period.

`facts` contains progress, queue, both, a profile alone or a project alone. Reject extra fields at every
level, nulls, empty objects, booleans as integers and fractional numbers. Counts
range from 0 to 100000000 and problem IDs from 1 to 100000000, inclusive.

| Object | Required fields and checks |
| --- | --- |
| `progress` | `problem_id`, `rounds`, `submits`, `ac_submits`. Accepted submissions cannot exceed submissions. Match `page_context.problem_id` whenever present. |
| `queue` | `date` (valid calendar day in `YYYY-MM-DD`), `overdue`, `due_today`, `problem_ids` (array of distinct IDs, at most five and at most the sum of the two counts). |
| `profile` | Standalone aggregate as defined by [LearningProfile](../../apps/api/coach_learning.py). The only optional field is `problem_id`, omitted exactly when `reason` is `none`. |
| `project` | One standalone `material` string of up to 3,200 Unicode code points including labels and separators. See [project practice](#project-practice). |

Keep the local dashboard, review scheduling and corrections on IF. Request an
interpretation only after the learner sends the explicit draft. Use `auto` with
no page, attachment, presentation or lesson step. IF signs the same envelope
as for progress. Never accept profile fields from the browser. Send only the
snapshot date, 1/7/30 local calendar days ending on it, submission and accepted
submission counts for that period and the preceding equal period, daily goal,
available minutes, due count, one focus category and its counts, self-reported
independent and assisted problem counts, a reported error category and at most
one recommendation with its reason. Zero minutes means unspecified. A missing
self-report is not evidence of mastery. Do not send raw events, notes or names.

The [profile probes](../../scripts/coach_profile_eval.py) use synthetic aggregate
fixtures. Run each in its own bound conversation and grade the final reply.
Verify authorization and revocation separately. The model receives current
facts for one turn. Quotations and analysis in an official reply can persist
in conversation history. Corrections affect new snapshots. Revoke affected
bindings to block further access to prior replies.

Zero counts and an empty ID list are valid. Omit missing sections and omit the
whole envelope when no material is available. Sign the entire envelope excluding
only `signature`. Preserve array order. The prefix ends with one LF.

```python
import hashlib
import hmac
import json

payload = json.dumps(unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
signature = hmac.new(
    learning_key.encode(), b"coach-learning-v1\n" + payload.encode(), hashlib.sha256
).hexdigest()
```

[Schema validation](../../apps/api/coach_learning.py) rejects malformed grants,
including invalid lifetime lengths, with 422. For a valid conversation binding,
the [verifier](../../apps/api/coach_grant.py) checks the MAC in constant time
before reservation or turn replay. Expired, premature, mismatched and forged
well-formed grants share a generic 403. The MAC leaves the payload readable.
Bind verified facts alongside text and other semantic evidence in the
[request digest](../../packages/threads/coach_requests.py). Exclude signature and
timestamps so fresh signatures over identical facts can retry. Changing, adding
or removing facts under the same Thread and token must return 409. Never re-sign
after permission loss. Expiry limits admission only.

## Project practice

IF confirms an ordered selection of redacted facts and their attribution with
the learner for each request. Keep original documents, repository coordinates,
source locations and the mapping to those locations on IF. Use `auto`, omit all
other attachments and presentation options, and send the exact public
`input_text` of `请根据本次确认的项目材料追问我一个问题。` with the usual client token.
Sign the following shape under `learning_context.facts`.

```json
{"project":{"material":"【S7】团队：消息重投与消费去重。【S1】本人：核对监控告警。"}}
```

Use one to eight distinct labels from S1 through S99 without leading zeros.
Count the complete signed string before any normalization. Send literal UTF-8.
If the selection exceeds 3,200 code points, ask the learner to narrow it and
confirm again. Never truncate a signed fact. Earlier 800-character selections
use the same signature, lifetime and request binding.
Start each entry with its label in full-width brackets and one of `本人：`,
`团队：`, `非本人：` or `待确认：`. Follow it with a nonblank fact without those
brackets. Adjacent entries may be separated by LF. Preserve the signed value
exactly. Send a corrected selection with fresh consent and a new token.

IF filters each selection by current owner, authorization, project and version.
AH receives no document coordinates and cannot verify these filters. Keep a
common technical subject in the confirmed wording when asking about two records.
After removing stale or inaccessible records, sign only the remaining facts
with a new token. A single surviving label retains its original number. With
no remaining facts, omit project practice. An expired grant cannot replay a
POST. Expiry alone does not revoke the conversation or erase a past question.
Revoke the binding to block access to an existing receipt.

AH keeps the first fact as the focus. A personal verification remit can link
to two team or third-party facts about the same mechanism when one describes
an implementation condition and the other describes an observable test.
For example, a cache test can check whether changing the order of entries
affects which keys survive a write. A disclaimer about writing the underlying
implementation does not withdraw a separate testing remit. AH checks the
[link](../../packages/core/project_checks.py) using public concepts, shared
identifiers and matching operations and assertions. This is a heuristic.
It cannot prove that a dependency was used or that a test ran.

For three linked facts without repository type markers AH supplies a
hypothetical change and an observation.
The model drafts an open question about that observation. AH accepts a single
question rebuilt from a limited public testing vocabulary. It replaces an
out-of-scope draft with a local comparison question. The response lists
the labels in focus, implementation, test order, such as `【S7】【S1】【S3】`.
Code identifiers, literal thresholds and user names have no insertion slots.

Otherwise AH may select one [related fact](../../packages/core/project_evidence.py)
to check responsibility, a denial, measurement conditions or a verification method.
An explicit project mismatch can veto an otherwise plausible match. When the
link is unclear AH uses the first fact alone. An explicit correction may narrow
the model input to the replacement task. The request digest still binds the
entire signed selection. Only the selected facts and their attribution enter
the budgeted model request. For one or two sources the model selects a
question from a [bounded set](../../packages/core/project_material.py).
An unrecognized nonempty selection on a normal completion uses the first
candidate. AH buffers the draft and emits only the local question and its
ordered labels, for example \`【S7】【S2】\` or just \`【S7】\`. Unknown ownership prompts a request for evidence. A technical
scenario is hypothetical and does not verify project claims. The public prompt
and cited question remain available in the bound Run and replay, which can
reveal the topic. They are excluded from later Coach model history. A project
request omits previous conversation history. The provider can still see the
selected facts, so IF must minimize and redact them before signing.

### Selected GitHub evidence

Before selecting material, IF can request an
[anonymous repository recommendation](coach-repository-choice.md).
That local ranking step receives only a bounded snapshot of temporary
codes, language categories and numeric bands. It cannot grant access.

InterviewForge (IF) owns GitHub App consent, the user's repository selection
and the read-only MCP client. It resolves a version, checks the repository
and PR relationship and rechecks permissions before each new selection. It
keeps credentials, repository locators, filenames, source links, commit IDs,
PR numbers and author identities on the site. The user must verify and
authorize each summary. AgentHub has no GitHub credential or tool invocation
in this flow. It cannot attest to the origin, authorship or freshness of a
summary, or learn of a revocation until IF withdraws the binding.

For repository-backed requests, the site can also sign a 64-character lowercase
hexadecimal `facts.project.scope_digest` derived from the confirmed repository
and immutable revision scope. The site owns the mapping and rechecks it on
every attempt. Browser-supplied hashes cannot confer authority. The digest
participates in request identity, even if the selected text is unchanged.
A changed digest, its removal or a material change on the same key must be
refused. Expiry and signature renewal alone do not change retry identity.
The scope is not part of the model prompt. Unscoped clients cannot detect a
repository change from identical excerpts on the platform alone.

The site must strip browser cookies and Origin before constructing Coach
requests. The platform refuses mixed browser and service identities.
For the separate voice protocol see [voice source proofs](voice.md#signed-voice-sources).

Use the same single-turn project grant or the approved voice brief. Start
each repository fact with `代码：`, `提交：`, `PR：` or `测试：` after the ownership marker.
Use the test label for an explicitly selected test file and show it to the
learner before signing. Treat assertions as expectations. Neither execution
nor a passing result follows from the label.
For example, this synthetic brief links a testing remit to three sources.

```text
【S1】本人：只负责缓存过期的回归验证，未参与底层实现。【S2】团队：代码：缓存过期时检查到期时间，当前时间大于等于到期时间时删除条目。【S3】团队：提交：缓存过期判断从大于改为大于等于。【S4】团队：PR：缓存过期评审要求补充恰好到期时的读取测试，断言读不到旧值。
```

The first record sets the focus. The question uses at most four related
records including any personal role and at most one of each repository kind.
The [selector](../../packages/core/repository_evidence.py)
keeps signed order. For code and a test, optionally accompanied by an initial
personal remit, IF must confirm that the sources belong to the same project
and the versions can be compared. A shared technical term is optional for
this selection. When the connection to the role is unclear, the question
can ask for evidence of that connection.

The same confirmation allows a code condition and a commit summary to be
compared when authorship is marked `待确认`. For this pair, or a single
unattributed code or commit rule, AH can send short technical conditions
to the model and include them in the question. Within the selection,
identifiers use consistent local aliases. The interviewer asks how to
check the behavior and leaves authorship open. Neither a completed rollout
nor a causal link is implied. A withdrawal, an explicit scope conflict,
or doubt about the condition itself blocks the comparison. The voice
panel uses the same rule without reading source labels aloud.

Other repository combinations use
a shared technical subject or distinctive identifier. Explicitly different
projects and versions veto a link. The
matching is heuristic. A PR suggestion does not establish implementation,
test results, merging or release. A code change does not identify its author.
If only a subset is available, sign it again with its original sparse labels.
Only the selected labels appear in the textual question. For this typed
repository path, the model receives a proposed check and selected concepts.
For explicitly approved tests and single untyped summaries, the check may
include short action and check descriptions, expected assertions, measurement
names, counts, units and a qualifying implementation condition. These fragments
can also appear in the final question. Check that they are safe to share before
authorizing the selection. Do not include private names, identifiers or paths.
For approved tests the model can also receive the selected role, rule and
test as ordered short phrases, with ownership. A short rule may occupy one
phrase. No raw file, commit message or PR description is needed. The
site must keep private identifiers out of the signed summaries.
A single untyped `待确认` summary can describe an observation without identifying
who did the work. AH maps it to public terms and labels it as a summary.
For example, an HTTP status can prompt a question about distinguishing
different outcomes with the same status. When a record describes a completion
step and a subsequent independent check, both the draft and the safe fallback
must use that later observation. An accepted export can still be incomplete.
After export finishes, the row count in the output file can test that claim.
For a replayed event, the check can preserve an explicit requirement for
one matching entry in an independent register. A lower bound, upper bound
or unknown count does not establish uniqueness. A single execution has its
own question vocabulary. The renderer rejects drafts that introduce
unsupported comparisons between software versions.
For batch inputs, a recognized defect and a later check of the expected set
take precedence over a generic response check. Small, explicit positions can
establish that the expected set excludes the sole defective item. Otherwise
the question asks about the specified set without inferring which item failed.
Input repetitions and final effect counts are separate. The same checks apply
to a test summary and a single untyped summary with unresolved ownership.
For a measured transition, preserve the checked object and the direction of
the expected change. The model may supply a complete question with the
required premise or just its verification question. A draft that drops the
condition, reverses the change, or invents a new premise cannot replace the
approved check. This is structural validation of explicit anchors. It cannot
establish arbitrary semantic entailment.
For approved test scenarios AH supplies the ordered conditions and expected
results. The model can ask one open question about a counterexample, a
control, a possible cause of failure or independent evidence without repeating
the premise. When a draft restates the case it must preserve the selected
phrases in order. An incomplete restatement cannot replace the original
conditions. AH checks for unsupported roles and measurements but cannot
detect every unsupported explanation. The selector may link a
verification role to an implementation and its expected outcomes even if the
test omits the object name. Explicit project and version conflicts still veto
the link.
AH adds citations and the role boundary. If the draft fails validation,
the local question retains the same evidence. A completed Run alone does
not establish that the question came from the model.
The safe comparison can include short approved phrases in the saved answer.
Long or ambiguous evidence can yield a narrower question about attribution.
An untyped status summary excludes the literal status and leaves authorship open.
Other unmarked briefs retain the existing project policy.
The output still reveals the general topic through the bound conversation.

### Offline selection check

Run the [checker](../../scripts/coach_project_check.py) from the repository
with the project Python. Pipe UTF-8 text to standard input. Use one signed
material value per line for batch mode, without the signature or JSON envelope.

```powershell
& .venv\Scripts\python.exe -IB scripts/coach_project_check.py --lines
```

Omit `--lines` for a single value containing line breaks. Each result has
`admitted`, `sources` and `fallback`. These describe content validation
assuming a valid grant, the selected labels and the local question category.
The check neither authenticates the grant nor predicts whether a model draft
will be accepted. It does not consult live credentials, a database or a model.

The local `scripts/voice_local.py --collab-github` lab uses synthetic
providers, one loopback Coach listener, a disposable database and synthetic
speech. Its HTTP and WS checks exercise the AH contract only. They do not
verify GitHub App installations, live MCP traffic or model quality.

## Visibility and retention

| Layer | What remains visible or recoverable |
| --- | --- |
| IF and ingress | IF filters credentials and limits fields before submission. AH [checks input again](../../apps/api/coach_privacy.py). Pattern matching can miss secrets. Text pasted into `input_text` becomes ordinary retained conversation text. |
| AH identity and ledger | [Bindings](../../packages/threads/coach_binding.py) retain workspace, actor, agent, subject, conversation, Thread and revocation time. The request ledger stores workspace, Thread, token and digest. These records remain linkable. |
| Model input | [Turn preparation](../../apps/api/coach_turns.py) binds material to the producing Run. [Inference](../../packages/agent_runtime/runtime_graph_inference.py) budgets it with the prompt. Project only verified facts from the envelope. Keep raw facts, page material and code out of persisted inputs, checkpoints, summaries and shared memory. Never pass the signed wrapper to the model. The provider sees admitted material and can retain copies under its own policy. |
| History and output | The [inline runtime](../../apps/api/coach_runtime.py) disables shared actor memory and semantic history lookup. Ordinary Thread history remains. Turns, Runs, steps and structured events can persist. Generated quotations can survive in replies, replay and later history. [Run reads](../../apps/api/routes/coach_runs.py) scope access to the binding and expose final output only on success. A reconnect reads events without reconstructing attachments. |
| Logs and copies | [Error handlers](../../packages/core/errors/handlers.py) use generic validation errors and record exception type and correlation IDs for unexpected errors. Disable content tracing and body/header dumps across IF, proxies, AH and model clients. Restrict path logs containing UUIDs. Exclude secrets, signatures, facts, attachments and SSE bodies from logs and retry jobs. Check crash reports, caches, checkpoints and backup rotation separately. |

## Delete, withdraw access and roll back

1. IF first blocks local reads, writes, streaming delivery, retries and background
   recall for every affected conversation. Persist the block and a durable
   revocation task together before losing the ownership mapping. Invalidate
   cached history and prevent late jobs from restoring it. Keep only routing
   identifiers and retry state in the task. Resolve credentials at delivery.
2. Send [DELETE](../../apps/api/routes/coach.py) to the conversation path above
   under the original subject. Matching retries return 204. AH locks the binding
   and stamps `revoked_at`. Future binding checks, including recreation, fail
   with 404. Treat a missing or mismatched binding as unresolved until reconciled.
   Retry outages and lost acknowledgements from the pending task after restart.
3. Keep local denial active during rollback and backup restore. Disable new
   projections, retain the revocation worker and reconcile outstanding blocks
   before reopening traffic. Never clear tombstones or feed revoked replies,
   summaries or learning records into a fallback. Renewed permission requires
   a fresh conversation. Limit retained quotations to controlled audit access.

The dedicated AH service runs one API process. After the binding commit it
blocks subsequent events for active local subscribers and requests cancellation
of matching running turns, including disconnected ones. It also checks the
binding when the first response read starts. This local notification does not
span replicas. Revocation cannot recall delivered bytes, dispatched prompts
or guarantee cancellation at the provider. DELETE does not purge Threads,
Runs, audit records or backups. No physical erasure deadline is established.

Before rollout, use synthetic markers to check provider input, subsequent history,
storage and logs separately. Exercise expiry, changed facts, renewed signatures,
cross-user reads, interrupted DELETE and restore with a pending task. Verify
denial even when old output remains recoverable by authorized auditors.
