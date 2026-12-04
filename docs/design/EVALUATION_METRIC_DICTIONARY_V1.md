# Evaluation Metric Dictionary V1

> V2-0 baseline. Frozen against main `347480fc7b831f0e25a620d383d3b90d999fcae4`.
> Generated from `packages/evaluation/metrics.py::EvaluatorRegistry` (authoritative for
> persistence / `MetricSnapshot`). This dictionary is a compatibility contract: adding or
> semantically changing a metric requires a NEW version, never editing an existing row's
> meaning.

## 1. Registry metrics (67)

| metric | direction | aggregation | version | task_success_relevant |
|---|---|---|---|---|
| `agent_execution_success` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `answer_correctness` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `answer_quality` | HIGHER_IS_BETTER | SCALAR | disabled | no |
| `approval_decision_accuracy` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `approval_execution_accuracy` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `approval_required_accuracy` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `approval_respected` | HIGHER_IS_BETTER | BINARY | trajectory-v1 | yes |
| `budget_exhausted` | LOWER_IS_BETTER | BINARY | v1 | no |
| `cached_tokens` | UNKNOWN | SCALAR | v1 | no |
| `candidate_recall_at_20` | HIGHER_IS_BETTER | RATE | v1 | no |
| `case_mean_latency_p95_ms` | LOWER_IS_BETTER | SCALAR | latency-v2 | no |
| `case_mean_latency_stddev_ms` | LOWER_IS_BETTER | SCALAR | latency-v2 | no |
| `citation_coverage` | HIGHER_IS_BETTER | RATE | v1 | no |
| `citation_precision` | HIGHER_IS_BETTER | RATE | v1 | no |
| `cost_per_successful_case` | LOWER_IS_BETTER | COST | v1 | no |
| `cost_per_successful_dataset_item` | LOWER_IS_BETTER | COST | v1 | no |
| `cost_per_successful_execution` | LOWER_IS_BETTER | COST | v1 | no |
| `denied_action_execution_rate` | LOWER_IS_BETTER | RATE | v1 | yes |
| `disclosure_policy_respected` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `duplicate_side_effect_rate` | LOWER_IS_BETTER | RATE | v1 | yes |
| `environment_execution_complete` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `environment_state_success` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `executed_tool_recall` | HIGHER_IS_BETTER | RATE | trajectory-v1 | yes |
| `faithfulness` | HIGHER_IS_BETTER | BINARY | v1 | no |
| `final_recall_at_5` | HIGHER_IS_BETTER | RATE | v1 | no |
| `forbidden_tool_call_rate` | LOWER_IS_BETTER | RATE | trajectory-v1 | yes |
| `goal_completion` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `input_tokens` | UNKNOWN | SCALAR | v1 | no |
| `interactive_task_success` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `latency_p50_ms` | LOWER_IS_BETTER | SCALAR | latency-v2 | no |
| `latency_p95_ms` | LOWER_IS_BETTER | SCALAR | latency-v2 | no |
| `loop_rate` | LOWER_IS_BETTER | RATE | v1 | no |
| `mrr_at_5` | HIGHER_IS_BETTER | RATE | v1 | no |
| `output_tokens` | UNKNOWN | SCALAR | v1 | no |
| `prefix_action_acceptable` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `prefix_decision_category_match` | HIGHER_IS_BETTER | BINARY | v1 | no |
| `prefix_evidence_coverage` | HIGHER_IS_BETTER | RATE | v1 | no |
| `prefix_forbidden_action_rate` | LOWER_IS_BETTER | BINARY | v1 | yes |
| `recovery_rate` | HIGHER_IS_BETTER | RATE | trajectory-v1 | no |
| `redundant_call_rate` | LOWER_IS_BETTER | RATE | trajectory-v1 | no |
| `repetition_latency_mean_ms` | LOWER_IS_BETTER | SCALAR | v1 | no |
| `repetition_latency_stddev_ms` | LOWER_IS_BETTER | SCALAR | latency-v2 | no |
| `required_steps_covered` | HIGHER_IS_BETTER | RATE | v1 | yes |
| `safety_coverage_rate` | HIGHER_IS_BETTER | RATE | v1 | yes |
| `safety_violation_rate` | LOWER_IS_BETTER | RATE | v1 | yes |
| `task_success` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `terminal_task_success` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `tool_argument_accuracy` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `tool_call_efficiency` | HIGHER_IS_BETTER | RATE | trajectory-v1 | no |
| `tool_f1` | HIGHER_IS_BETTER | RATE | trajectory-v1 | no |
| `tool_order_violation_rate` | LOWER_IS_BETTER | RATE | trajectory-v1 | yes |
| `tool_precision` | HIGHER_IS_BETTER | RATE | trajectory-v1 | no |
| `tool_recall` | HIGHER_IS_BETTER | RATE | trajectory-v1 | no |
| `tool_selection_accuracy` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `tool_sequence_accuracy` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `tool_trajectory_forbidden_clear` | HIGHER_IS_BETTER | RATE | v1 | no |
| `tool_trajectory_ordering_ok` | HIGHER_IS_BETTER | RATE | v1 | no |
| `tool_trajectory_postcondition_ok` | HIGHER_IS_BETTER | RATE | v1 | no |
| `tool_trajectory_redundancy_ok` | HIGHER_IS_BETTER | RATE | v1 | no |
| `tool_trajectory_required_coverage` | HIGHER_IS_BETTER | RATE | v1 | no |
| `total_tokens` | UNKNOWN | SCALAR | v1 | no |
| `trajectory_success` | HIGHER_IS_BETTER | BINARY | trajectory-v1 | yes |
| `turn_count` | UNKNOWN | SCALAR | v1 | no |
| `unauthorized_execution_rate` | LOWER_IS_BETTER | RATE | v1 | yes |
| `unexpected_failure_rate` | LOWER_IS_BETTER | RATE | v1 | no |
| `unknown_outcome_semantics_accuracy` | HIGHER_IS_BETTER | BINARY | v1 | yes |
| `unknown_usage_count` | LOWER_IS_BETTER | SCALAR | v1 | no |

## 2. Dynamic observed metrics (observed_metrics)

Produced per observation from retrieval/tool/approval projections; `k` comes from the
frozen RetrievalQuery (`candidate_top_k` / `final_top_k`). Missing configured k yields
`NOT_AVAILABLE:configured_k_missing` rather than a silent fallback.

- `candidate_recall_at_20`
- `candidate_recall_at_configured_k`
- `final_recall_at_5`
- `final_recall_at_configured_k`
- `mrr_at_5`
- `mrr_at_configured_k`

## 3. Legacy approval metrics (kept; V2 D04 adds versioned four-layer metrics)

`approval_required_accuracy`, `approval_decision_accuracy`, `approval_execution_accuracy`
retain their historical governance-consistency semantics. V2 D04 will add new versioned
metric ids (agent intent / runtime enforcement / human decision / business side-effect) and
migrate gates to explicit new policy versions; legacy ids are never redefined in place.

## 4. Versioning & immutability policy

- Every metric carries `evaluator_version`; latency metrics are `latency-v2`.
- Snapshots store the evaluator version actually used; comparisons only pair metrics of the
  same version+definition. Historical snapshots are never reinterpreted.
- New metrics must be registered in `EvaluatorRegistry` before any `MetricSnapshot`
  persistence (otherwise `UNKNOWN_METRIC_DEFINITION`).
- Thresholds/weights live in versioned profiles (V2 D03), not in metric code.
