# Coach action proposals v1

AgentHub (AH) parses one explicit user command and returns a stable proposal.
InterviewForge (IF) owns authorization, confirmation, the local action ID and
all execution. A successful proposal leaves the action unconfirmed. This is
the integration contract, independent of chat and its streaming lifecycle.

## Backend request

`POST /api/v1/coach/conversations/{conversation_id}/proposals` on
`127.0.0.1:18084`. Use the same `Authorization: Bearer <IF_COACH_TOKEN>` and
`X-Coach-Subject` as the [bound conversation](coach-privacy.md). IF resolves
both IDs from the authenticated account and generates a stable token per
logical request. Send only these two JSON fields.

```json
{"input_text":"把第146题加入明日学习计划","client_token":"0123456789abcdef0123456789abcdef"}
```

`input_text` is 1–300 characters. `client_token` is exactly 32 lowercase hex
characters. Accept only a complete command typed by the user. Never extract
actions from selections, attachments, quoted text, history, model output or
compound commands. Do not forward page or learning context.

HTTP 200 returns exactly four fields. The example uses a synthetic Thread.

```json
{
  "thread_id": "85d4a9ea-51b5-4b82-903e-943b2c406f38",
  "proposal_id": "af923182-c33b-5011-a453-0852ea4b7b0d",
  "tool_name": "pin_problem_for_tomorrow",
  "arguments": {"problem_id": 146}
}
```

| Exact command example | Tool | Exact arguments |
| --- | --- | --- |
| 把第146题加入明日学习计划 | `pin_problem_for_tomorrow` | `{"problem_id":146}` |
| 将第146题标记为薄弱 | `mark_problem` | `{"problem_id":146,"mark":"weak"}` |
| 将第146题标记为已掌握 | `mark_problem` | `{"problem_id":146,"mark":"mastered"}` |
| 将第146题标记为复习中 | `mark_problem` | `{"problem_id":146,"mark":"reviewing"}` |
| 将第146题标记为清除标记 | `mark_problem` | `{"problem_id":146,"mark":"clear"}` |
| 把每日学习目标设置为3轮 | `set_daily_goal` | `{"rounds":3}` |
| 同步LeetCode | `sync_leetcode` | `{"full":false}` |
| 完整同步LeetCode | `sync_leetcode` | `{"full":true}` |

The [parser](../../apps/api/coach_intent.py) matches the entire string without
trimming. Use ASCII decimal digits without leading zeros.
Problem IDs are integers from 1 through 100000000. Daily rounds range from
1 through 50. Require JSON booleans for `full`. Reject extra keys and coercion.

| HTTP | IF handling |
| --- | --- |
| 422 `COACH_ACTION_UNSUPPORTED` | No exact match. Ask for a single supported command. |
| 422 validation or policy violation | Stop before creating a local action. |
| 409 | Token already reserved for different semantics or ordinary chat. Do not silently issue a new token. |
| 404 | Missing, mismatched or revoked binding. Stop and check ownership. |

## Replay and confirmation

1. AH checks the [binding](../../packages/threads/coach_binding.py) before
   deterministic allowlist parsing. AH persists neither command text nor a
   proposal record. It reuses [coach_requests](../../packages/threads/coach_requests.py)
   for a semantic digest keyed by workspace, Thread and token. Proposal and
   chat digests must be distinct. There is no model call, model charge, Turn,
   Run, tool dispatch or AH-generated site action ID.
2. After a lost proposal response, recheck access and repeat the same request
   with the same token. Expect the same proposal ID and payload. Verify the
   returned Thread against the saved binding. Recompute the
   [proposal ID](../../apps/api/coach_proposal.py) with
   `uuid5(UUID(saved_thread_id), "coach-proposal-v1/" + client_token)`.
   This ID does not bind arguments. Independently match the tool and every typed
   argument to the original command. Reject any mismatch or conflicting ID.
3. IF durably links the account, conversation, Thread, request token and
   proposal ID to one local `ActionRequestStore` record and its validated
   arguments before showing confirmation. Concurrent retries must recover
   that same record. Scope every lookup, confirmation and cancellation to the
   authenticated owner. A proposal ID alone grants no access.
4. The existing IF confirmation UI shows the target, exact change and scope.
   Distinguish full synchronization explicitly and warn that it may revisit
   the entire linked account history. Require a deliberate confirmation.
   Recheck ownership, permission, binding and pending state at dispatch.
   Cancellation or revocation before dispatch blocks execution, including
   stale confirmations. Only IF `ActionService` may claim and dispatch the
   action once. Repeated confirmations return its recorded state.

## Reconcile uncertain execution

Keep the confirmation decision separate from execution status. If dispatch
may have occurred and the result is unconfirmed, persist `UNKNOWN_OUTCOME`.
Never automatically retry, mint a replacement action or infer success from a
proposal replay. Cancellation after dispatch cannot guarantee reversal.

Use the owner-scoped IF action record to correlate the proposal, dispatch
receipt and authoritative target state. Record the evidence and resolution
under the original local action ID. Leave inconclusive cases pending manual
review. There is no AH Run to poll or cancel. Keep credentials, command bodies
and proposal payloads out of operational logs.
