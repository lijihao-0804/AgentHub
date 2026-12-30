# AgentHub Final Benchmark Suite (`benchmarks/final_benchmark/`)

Reusable, self-contained benchmark utilities and verification entry points that call
production AgentHub modules directly (`packages.agent_runtime.structured_refund_decision`,
`packages.agent_runtime.refund_authority`, `packages.evaluation.scoring.hybrid_judge`).

## Quick Start (Zero API Cost)

```powershell
# 1. Offline observation-level recompute of all published E0-E8 & P0/P1 archives
& .venv\Scripts\python.exe -O -B -X utf8 -m benchmarks.final_benchmark.cli recompute

# 2. Zero-cost smoke test of production runtime modules & budget/statistics helpers
& .venv\Scripts\python.exe -B -X utf8 -m benchmarks.final_benchmark.cli smoke
```

## Design Rules

- Zero personal absolute paths, zero API keys, zero raw provider receipts, zero third-party datasets.
- Production code under `packages/` never imports from `benchmarks/`.
- Unified SQLite `BenchmarkBudget` enforces atomic `BEGIN IMMEDIATE` reservation, idempotent
  settlement, and strict ceiling / unknown-count gates.
