# Wave 7.6 7A-bis Saga V4.1

## Status

The engineering candidate passed the isolated PostgreSQL deterministic conformance gate. Paid DEV and independent challenge dispatches are `NOT_RUN` in this wave. The report therefore makes no model-efficacy claim.

- Runtime profile: `wave7-saga-v4`
- Database: `agenthub_saga_cancel_test`
- Cases: 9
- Families: `{"T2": 2, "T4": 4, "T5": 1, "T8": 2}`
- Provider calls: 0
- Oracle V3 PASS cases: 9/9
- Evidence: [`saga_v41_evidence.json`](evidence/exp-e35/saga_v41_evidence.json)

The cases cover T2, T4 compensation and rebuild, T5 cancellation boundaries, and T8 recovery. Persisted intent and order state is used for resume, and cancellation does not authorize a later approval for the withdrawn intent.

## Limits

This is a deterministic runtime and PostgreSQL conformance result. The paid DEV 60×2 gate and independent 60×2 blind acceptance remain `NOT_RUN`, so no statistical comparison against the historical baselines is reported.
