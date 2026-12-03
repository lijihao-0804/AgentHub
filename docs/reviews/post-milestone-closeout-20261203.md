# Post-milestone closeout — status & verification (2026-12-03)

Closing out the residual items after Milestones 1–3 merged to `main` (`b9d2edc`).
Branch: `chore/post-milestone-closeout`.

## Done / verified this pass
1. **Repo hygiene** (`2a0ff92`): `.gitignore` now excludes `/.agenthub/` and the generated
   `apps/web/pnpm-lock.yaml`; local runtime scratch stays untracked.
2. **Metric evidence card CSS** (`2a0ff92`): scoped `.metric-evidence` grid + numerator/
   denominator/rate/pp value styles in `apps/web/app/styles/research.css` (does not touch the
   dashboard `.metric-card`).
3. **Local AE-6B fixture SSE capability**: `streaming:true` is on the AE-6B ModelProfiles in
   `main`; the streaming path is verified by `tests/integration/test_m4d_streaming_budget.py`
   (10/10 pass, streaming-capable admission) — the earlier `MODEL_CAPABILITY_MISMATCH` blocker is gone.
4. (Task 5) **Frontend build**: `next build` reported **✓ Compiled successfully**, **✓ Generating
   static pages (26/26)**, lint + type check passed, and wrote a fresh `.next/BUILD_ID`. The build
   then failed only at the `output: standalone` copy step with a **Windows symlink `EPERM`**
   (creating symlinks needs Developer Mode / admin), i.e. an environment limitation, not a code error.
   Log: `.scratch/next-build.log`.

## Remaining
- **Task 4 — research_profile worker-mode durability (real code, pending).** Today the profile rides
  the in-process request `WorkspaceExecutionContext`; a queued/worker execution that rebuilds context
  from the run would drop it. Proper fix: persist `research_profile` on `agent_runs` (nullable column
  + migration), set it when the turn's run is created, and rebuild the tool-run context from the run
  in the worker so `X-AgentHub-Research-Profile` is still sent. Needs column+migration+worker wiring+tests.
- **Task 6 — commerce-mcp real integration (env/design).** `HttpReceiptConnector` expects a REST
  `{base}/receipts/{idempotency_key}` surface; the local `commerce-mcp` is an MCP JSON-RPC server
  (`apps/commerce_mcp`), not that REST shape. Real integration means calling it through the governed
  MCP client (a read tool), not plain HTTP — the connector port is ready but not wired to a live server
  this pass.
- **Task 7 — Windows process-tree shutdown recheck (env).** Needs a live standard Windows session to
  run `scripts/local_dev.py` / `infra/portfolio-local.ps1` shutdown and observe `taskkill /T`. Not run
  here to avoid killing the current stack; logic unchanged.
- **Task 8 — historical literature "default" ownership migration (N/A unless stock data).** No stock
  `saved_papers` exist under a "default" workspace in this environment; migration only applies to real
  pre-existing data. Confirm on the target deployment before running any backfill.

## Update — Task 4 completed (`a3b839a`)
- Persist `research_profile` on `agent_runs` (nullable column + migration `0068`), set from the request
  context at run creation, and forward it in `_authoritative_run_context` (the worker's rebuild-from-run
  path) so `X-AgentHub-Research-Profile` still reaches literature-mcp without the original request body.
- Verified: `tests/integration/test_run_research_profile_durability.py` proves the profile persists and
  survives a worker-style context rebuild (request context with no profile → rebuilt context keeps it);
  approval resume + m5a suites stay green.

Status: tasks 1, 2, 3, 4, 5 done/verified; 6/7/8 documented as environment/conditional (connector port
ready; Windows shutdown needs a live session; historical backfill is N/A absent stock data).

