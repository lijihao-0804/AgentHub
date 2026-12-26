# Anonymous repository recommendation

InterviewForge (IF) can ask AgentHub (AH) to choose a starting point for an
interview within a user's current GitHub App selection. The response grants
no access. Only IF knows the repository behind a code or can read it.

## Request

Use the existing bound Coach conversation, backend bearer and
`X-Coach-Subject`. Send `POST /api/v1/coach/conversations/{conversation_id}/repository-choice`
with a UTF-8 JSON object of at most 4096 bytes, `Content-Type: application/json`
and no content encoding, query, cookies or origin. This is a separate request
from the signed project question. Replace the example expiry with the current
Unix time in seconds plus 90.

```json
{
  "expires_at": 1900000000,
  "candidates": [
    {"code":"R01","language":"python","size":2,"recent":1,"commits":3,"tests":2,"prs":2},
    {"code":"R02","language":"go","size":3,"recent":3,"commits":2}
  ]
}
```

* IF limits each snapshot to 1–20 currently readable candidates. Assign
  unique, randomly shuffled codes `R01` through `R20` for this snapshot only.
  Keep the mapping scoped to the user, authorization and request. Expiry must
  be in the future and at most 120 seconds away. Discard expired mappings.
* Each candidate requires a code and language. Use `python`, `java`, `javascript`,
  `typescript`, `go`, `rust`, `c`, `cpp`, `csharp`, `kotlin`, `swift`, `php`, `ruby`,
  `scala`, `dart`, `shell`, `vue` or `html`. Use `other` or `unknown` only on
  candidates. Set optional top-level `target_language` to a specific language
  only when the user has selected one.
* Use comparable statistics already available within the grant. Omit missing
  statistics. Do not read more files to fill gaps. Include no names, stable
  IDs, paths, source, descriptions, account data, credentials or other text.
  Duplicate keys, nulls, extra fields and out-of-range codes are rejected.
* When the learner asks IF to choose automatically, IF may set
  `"tie_break":"latest_push"` and include `push_rank` on each candidate.
  Use only the latest push time already visible to IF. Rank descending by
  whole seconds, with rank 1 for the newest. Equal seconds share a rank,
  for example 1, 1, 3. Use strict integers from 1 to 20. Keep timestamps on
  IF. Omit both fields for one candidate or any missing push time. Array
  order and candidate codes must remain independent of push order.

| Optional integer bin | 0 | 1 | 2 | 3 |
| --- | --- | --- | --- | --- |
| `size`, KiB | empty | 1–99 | 100–9999 | ≥10000 |
| `recent`, days since last push | >365 | 91–365 | 31–90 | 0–30 |
| `commits`, available commits | 0 | 1 | 2–9 | ≥10 |
| `prs`, available pull requests | 0 | 1 | 2–9 | ≥10 |
| `tests`, available test signals | 0 | 1 | 2–9 | ≥10 |

## Decisions

The example returns HTTP 200 with
`{"decision":"recommend","candidate":"R01","reason":"evidence"}`.
A clarification returns HTTP 200 with
`{"decision":"clarify","candidate":null,"reason":"ambiguous"}`.
Prompt for a preference or explicit selection on `ambiguous`, a better
supported choice on `insufficient`, or a different language on `no_match`.
Never pick the first entry after a clarification or error. An invalid snapshot
returns the standard 422 envelope. Missing, foreign and revoked bindings
cannot be used. Responses to valid requests have `Cache-Control: no-store`.

The [local pairwise model](../../packages/core/repository_choice.py) fits
fixed synthetic preferences once per process. A specific language is a hard
filter. A known empty repository is excluded. A candidate needs evidence
of a commit, PR or test, or both a nonempty size and a known recency band.
A single matching candidate must meet the same evidence requirement. A known
recency band of zero is valid with a nonempty size. Missing recency is unknown.
Only four numeric features reach the model after budget admission. Size,
identity and list order confer no ranking advantage. Missing signals add no
positive evidence. A lead below two-to-one model odds calls for clarification.
These preferences have no calibration against user outcomes. They cannot
establish authorship, quality or ability.

The optional tie-break runs only after evidence scoring. A single eligible
candidate or a clear winner still receives `reason="evidence"`. When the
lead is below two-to-one, restrict the choice to candidates within that
margin of the best score. If all eligible candidates have ranks and exactly
one leader has the smallest rank among those leaders, the response is
`{"decision":"recommend","candidate":"R02","reason":"latest_push"}`
for a winning R02. Missing ranks or a tie for that minimum leave the
decision ambiguous. Rank alone cannot qualify a candidate, and without
the explicit option the previous decision applies. No ordinal is passed
to the evidence model.

AH makes no provider or GitHub request, stores no mapping and creates no
turn, Run or request reservation. An unexpired snapshot can be evaluated
again. IF must correlate the response to that exact snapshot, check that
the returned code belongs to it, and recheck authorization and version
before reading through the read-only MCP client. Reject late responses
after a selection change or revocation. Keep the existing separate consent
for [project evidence](coach-privacy.md#selected-github-evidence).
