# ADR-021 Evaluation package boundaries and offline studies

EVAL-06 and EVAL-12 · Implemented in the working tree

## Product imports

New callers should import these names from the indicated package under
`packages.evaluation`. Existing callers can keep the public product imports.

| Package | Ownership |
| --- | --- |
| `datasets` | `EvaluationDatasetService`, scenario schemas, validation, content hashes and case derivation. The API and experiment builder consume these interfaces. |
| `execution` | `CaseExecutionDriver`, `PreparedCaseExecution`, `CaseExecutionObservation` and `EvaluationDriverRouter`. Drivers and replay use these contracts without importing the runner. |
| `environments` | `TaskEnvironment`, `UserSimulator`, fixtures and the worker's `ENVIRONMENTS` registry. Each case gets its own fixture. |
| `scoring` | Existing profile, scorer, reducer and identity interfaces remain the scoring entry points. |
| `statistics` | Trial outcomes, paired tests, intervals and reliability functions live in `statistics.methods`. The package exports the former module's public names. |
| `governance` | `EvaluationApprovalActorProvider` resolves a distinct approval actor. Build identity providers are exported here from their existing implementation. |
| `online` | Existing sampling, terminal observation and online scoring services retain their entry points. |

## Compatibility

- The top-level package keeps its public export list. The old `service`, `validation`,
  `scenario_contracts`, `driver_router`, `environment`, `environment_registry`,
  `user_simulator` and `approval` modules explicitly re-export the same objects.
  Remove a compatibility module only after checking downstream consumers.
- The runner and drivers still expose the shared case types. The runner, interactive
  lifecycle, worker composition, build identity provider and statistics service retain
  their operational module paths. Tests replace dependencies at their existing lookup
  sites. No import hooks or module aliasing are needed.
- Alembic loads `env_registry` for the persisted `EvaluationEnvironmentProfile`.
  The runtime registry in `environments` selects the fixture implementation.
  ORM metadata, migration history, Celery task names and persisted envelopes are unchanged.
- Policy, evidence, history and calibration retain their existing ownership. This
  change leaves drift detection and active release-gate logic in place.

## Research placement

Searching the repository for the five module names and study entry points found direct
Python consumers only in the three tests below. None of the five was exported by
`packages.evaluation.__all__`. Direct research imports change from
`packages.evaluation.<module>` to `benchmarks.evaluation.studies.<module>`.
There are no forwarding imports from production into the top-level benchmark tree.

| Module | Reason for keeping it offline | Consumer under `tests/unit` |
| --- | --- | --- |
| `pairwise` | Elo and Bradley–Terry rank supplied matches. A production pairwise judge would also need to generate and record decisions. | `test_e6_pairwise_budget_ab.py` |
| `budget_curve` | Capability curves summarize past results. Runtime budget admission stays with the runner. | `test_e6_pairwise_budget_ab.py` |
| `prompt_sensitivity` | Prompt permutations belong in controlled studies. Published prompts stay frozen. | `test_e5_kv_cache_and_prompt_sensitivity.py` |
| `kv_cache_eval` | The four-arm cache experiment requires explicit benchmark invocation and a supplied gateway. | `test_e5_kv_cache_and_prompt_sensitivity.py` |
| `eval_agent` | The audit orchestrator produces offline reports. Formal execution depends on the worker's durable leases, evidence and pricing. | `test_eval_agent.py` |

The existing `packages.evaluation.benchmarks` package serves product dataset import
adapters. Its dataset conversion contract is covered by
`tests/integration/test_eval_benchmark_import_v26d.py`.

## Verification

`tests/unit/test_eval_package_boundaries.py` checks object identity across public paths,
envelope replay, worker and API composition, ORM registration and import direction.
Run the existing dataset, statistics, scenario, interactive, worker and study tests
alongside it. Offline Alembic SQL generation checks the migration import graph without
applying database changes.
