# MEM-03, MEM-04 and MEM-06 verification

The focused offline suite passed 143 tests with one Starlette/AnyIO
deprecation warning. Ruff lint and format checks passed for the four Python
files changed in this review. The shared workspace contained parallel edits.
HEAD at final inspection was `2697b8295d1dbcd7f74d70356319ea66f0c48c96`.
The results cover the working files, including uncommitted changes.

## Diagnosis and checks

The old composition test expected an arbitrary fake embedder to activate
memory scoring with both semantic switches off. The production path requires
an independent opt-in for each consumer and a local BGE-M3 adapter. Twenty
cases now exercise four switch combinations across five adapter settings.
Both consumers reject adapters exposing a remote endpoint or API key. The
default path leaves both scorers disabled.

| Requirement | Verified behavior |
| --- | --- |
| MEM-03 | Private creation retains normalized tags, condition and expiry. Conflicting scope returns 409. Inactive tags exclude the row before scoring. The rendered note carries the condition. |
| MEM-04 | An editor can PATCH active tags and `hybrid_v1` and the published spec retains them. Offline vectors recover a cross-language match. Without scores the hybrid filter falls back to lexical overlap. |
| MEM-06 | Private is the default view. Shared and combined views redact team provenance and exclude other users' private rows. A relevant team constraint suppresses a conflicting personal preference during selection. Private invalidate and reactivate work. Shared updates and foreign private updates return 404. |

The [API contract](../api-contracts.md#long-term-memory-what-a-human-may-do-to-it)
describes the request fields and permissions. No endpoint or permission
expansion was needed. The [route tests](../../tests/unit/test_memory_reviewer_routes.py)
use the FastAPI app in process with injected workspace identity and an
SQLite-backed session adapter. Draft loading and refresh are stubbed for
PATCH. Publication and frozen parsing run locally. This verifies route and
service logic without testing live authentication, PostgreSQL RLS, a browser
client or model quality. No paid or remote model requests were made.

## Reproduce from the repository root

```powershell
$files = @(
    "memory_user_scoped_upgrade", "memory_reviewer_routes", "mem_p1a_governance",
    "memwire_runtime", "b3_memory_admin_api", "mem07_thread_history",
    "memory_and_history_semantic", "memory_selection_policy", "b2_memory_snapshot_replay",
    "mem08_extractor", "h1_production_composition", "hardening_composition"
) | ForEach-Object { "tests/unit/test_$_.py" }
.venv/Scripts/python.exe -m pytest -o addopts="" -q @files --tb=short
```
