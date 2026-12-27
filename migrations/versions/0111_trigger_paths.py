"""Pin the lookup path of verified pre-0083 public trigger functions.

Run preflight_sql() on the target connection to list decisions without DDL.
Use the normal serialized migration window (no concurrent function/trigger DDL).
This is a forward-only hardening change. Downgrade retains the function paths:
an administrator may have chosen even the exact same path independently.
"""

from alembic import op

revision = "0111_trigger_paths"
down_revision = "0110_workspace_guards"
branch_labels = None
depends_on = None


# Frozen SHA-256 of the final UTF-8 prosrc and the complete trigger binding set.
# 0033 shares 0032's extraction guard. 0043 replaced 0041's job scope guard.
# Do not dynamically import old migrations, scan prefixes or infer names from the DB.
_MANAGED = {
    # 0032
    "wiki_guard_compilation": (
        "9e79f75e57fdcaf01a848500369cbbb35364dc56be60e5e920a2873957ac4635",
        ("wiki_compilations.wiki_compilation_guard",),
    ),
    "wiki_guard_page": (
        "5b8f25d47eda92f7b91c7350afb74ac7723d6a80d490102eece204390f160e63",
        ("wiki_pages.wiki_page_guard",),
    ),
    "wiki_guard_extraction": (
        "ea2dc4a2914c2c5c46091793a5a40ce0ac3325cade6add53ac0b138d9ae44000",
        (
            "wiki_extractions.wiki_extraction_guard",
            "wiki_source_revocations.wiki_revocation_guard",
        ),
    ),
    # 0041
    "thread_summary_guard_source": (
        "d1751dc6a87a3258de6e8f2e62b296bacf9dce958de39e273f08a10c2fb8858c",
        ("thread_summary_job_sources.thread_summary_source_guard",),
    ),
    "thread_summary_guard_dispatch": (
        "d7afd3150ebea0a63c09f808c0ad153ebeb35ad4050434ee1315baf2ae47cf64",
        ("thread_summary_dispatches.thread_summary_dispatch_guard",),
    ),
    "thread_summary_require_dispatch_commit": (
        "90574243097d5d94709b813714928a69510f1c34cdd6956759c6c13618514c0e",
        ("thread_summary_dispatches.thread_summary_dispatch_commit_guard",),
    ),
    "thread_summary_guard_response": (
        "061765e6561f22644420656a5ce4c1ed2c8eb57b5d55e8337aa16c8413994f56",
        ("thread_summary_responses.thread_summary_response_guard",),
    ),
    "thread_summary_guard_artifact": (
        "32dba10b60a2f4590dea232b4f0bfc506b26e760f2cd36d41aa84a81621f261c",
        ("thread_summary_artifacts.thread_summary_artifact_guard",),
    ),
    # 0042
    "thread_summary_eligibility_guard": (
        "0db1f6eb58118f16d92affaab1371461cfb673d1285bab24680dea445c4c99f6",
        ("thread_summary_eligibility_records.thread_summary_eligibility_guard_trigger",),
    ),
    # 0043
    "thread_summary_guard_job_scope": (
        "38e0e4d7689bfa3c39d2d11c4824e28485f7f8a55046b25d74e282fc572f7cb8",
        ("thread_summary_jobs.thread_summary_job_scope_guard",),
    ),
    # 0044
    "thread_summary_guard_evidence_identity": (
        "70445dd3a0bbf0e0bcd86a9d9755a0d5eabaf7f94d2e868fe5b62b4b683f9abf",
        ("thread_summary_jobs.thread_summary_evidence_identity_guard",),
    ),
    # 0045
    "run_budget_guard_account_identity": (
        "e65ffa42d814ab6d47a28ac38d855698d2c81b465576a1a120dcec0253eba151",
        ("run_budget_accounts.run_budget_account_identity_guard",),
    ),
    "run_budget_guard_attempt_evidence": (
        "9179b9b72a77123c3c50f603e4128150fca49841609e23904b72822e47e0d829",
        ("run_budget_attempts.run_budget_attempt_evidence_guard",),
    ),
    "run_budget_verify_account_totals": (
        "55d5f6d1089d5a577ae1bf704bd91bdac9ab03639aa49a2a7034583465aae252",
        ("run_budget_attempts.run_budget_attempt_totals_guard",),
    ),
    # 0046
    "summary_review_reject_change": (
        "63f1f31ef888eb2d80e92e173293f44c325b4bf6d3c4cd83d1bfde8e524c4e8e",
        (
            "summary_review_excerpts.summary_review_excerpts_append_only",
            "summary_review_excerpts.summary_review_excerpts_reject_truncate",
            "summary_review_job_bindings.summary_review_job_bindings_append_only",
            "summary_review_job_bindings.summary_review_job_bindings_reject_truncate",
            "summary_review_records.summary_review_records_append_only",
            "summary_review_records.summary_review_records_reject_truncate",
            "summary_review_sources.summary_review_sources_append_only",
            "summary_review_sources.summary_review_sources_reject_truncate",
        ),
    ),
    "summary_review_validate_record_insert": (
        "ae3fd7163ba0217bdee99f52b4764bb0f725cb02d2129055f19e3b019bef88a8",
        ("summary_review_records.summary_review_records_validate_insert",),
    ),
    "summary_review_validate_source_insert": (
        "34d9d98a4164cc877285eb5d6f97d101e0329d509b8742baa41e75cf02ad4dab",
        ("summary_review_sources.summary_review_sources_validate_insert",),
    ),
    "summary_review_validate_excerpt_insert": (
        "c77f91be9a2c9ea81976164dca6ab87770ed8140fd3ae95f0ba7248de9455056",
        ("summary_review_excerpts.summary_review_excerpts_validate_insert",),
    ),
    "summary_review_verify_children": (
        "68819a247071f2eeecc2d411f7527e394bdc5466272a2c14f7a3c2281d9a4ac2",
        ("summary_review_records.summary_review_records_verify_children",),
    ),
    "summary_review_validate_job_binding_insert": (
        "02b122af00364af79f450f796f3a650d0d14073f0da7b719115bdacedba3d3c9",
        ("summary_review_job_bindings.summary_review_job_bindings_validate_insert",),
    ),
    # 0047
    "thread_summary_guard_checkpoint_binding": (
        "503ea0e7c3010a1826065049578d9158d09d5fadf203c5b9085b48cc6be1b96b",
        ("thread_summary_jobs.thread_summary_checkpoint_binding_guard",),
    ),
    # 0051
    "interactive_episode_guard": (
        "d0e9b9d5f66a235ccd4da120fc4f3359643657b9100fc006b2223c5865f95c1a",
        ("evaluation_interactive_episodes.interactive_episode_evidence_guard",),
    ),
    "interactive_episode_turn_guard": (
        "296c5a0f36bbf12ddcdb7530bda73961ca5e9d569fdf9d93055c5c910ac695dd",
        ("evaluation_interactive_episode_turns.interactive_episode_turn_evidence_guard",),
    ),
    # 0053
    "case_budget_guard_account_identity": (
        "bef9f0fffe2720c7f64684ec996efb447a681e78fa8a97d2354cd3c62b02cecb",
        ("case_budget_accounts.case_budget_account_identity_guard",),
    ),
    "case_budget_guard_run_case_binding": (
        "f95edc623781f2363aba6dae5315665182fa86637c45911dfadbae5f43ab6477",
        ("run_budget_accounts.run_budget_case_binding_guard",),
    ),
    "case_budget_guard_attempt_binding": (
        "355062c37770f0d0bfdf0694d6cd51125da4a816043bf3b5e4e493d3f3270c46",
        ("run_budget_attempts.run_budget_case_attempt_guard",),
    ),
    "case_budget_verify_account_totals": (
        "9892fcb1c2ff0b3d3c3077398eb58c14936fa9c00ca8680e40aee2d8ddb31ad1",
        ("run_budget_attempts.case_budget_attempt_totals_guard",),
    ),
    "case_budget_guard_run_binding_evidence": (
        "938bbfe9c0da9b47ce493126a0ce2680a6791a98a519bad44c0ce61267d3ac63",
        ("case_budget_run_bindings.case_budget_run_binding_evidence_guard",),
    ),
    "case_budget_guard_response_observation": (
        "d3fadedb1c13d8ffac68558f893807f114f04ef7499836b883b526a6184c61b4",
        ("case_budget_response_observations.case_budget_response_observation_guard",),
    ),
    # 0082
    "workspace_membership_fill_organization": (
        "73034622d15e3aa9f877c53e6c1887117406775da9223012d029976ca784233c",
        ("workspace_memberships.workspace_membership_fill_organization",),
    ),
}


def preflight_sql() -> str:
    """Read only the catalogs. Return names and decisions, never bodies or GUC values."""
    # All literals are frozen below the migration boundary, including the names
    # supplied to format(%I). No path or identifier comes from deployment input.
    rows = []
    for name, (digest, bindings) in _MANAGED.items():
        links = ", ".join(f"'{link}'" for link in bindings)
        rows.append(f"('{name}', '{digest}', ARRAY[{links}])")
    values = ",\n".join(rows)
    return f"""
    WITH managed(name, digest, bindings) AS (VALUES {values})
    SELECT m.name,
        CASE
            WHEN pg_catalog.current_schema() IS DISTINCT FROM 'public' THEN 'other_schema'
            WHEN p.oid IS NULL THEN 'absent'
            WHEN p.prokind <> 'f' OR p.proretset OR p.prosecdef OR p.provariadic <> 0
                OR p.proallargtypes IS NOT NULL
                OR p.prorettype <> 'pg_catalog.trigger'::pg_catalog.regtype
                OR p.prolang IS DISTINCT FROM (
                    SELECT oid FROM pg_catalog.pg_language WHERE lanname='plpgsql'
                )
                OR EXISTS (
                    SELECT 1 FROM pg_catalog.pg_depend d
                    WHERE d.classid='pg_catalog.pg_proc'::pg_catalog.regclass
                        AND d.objid=p.oid AND d.deptype IN ('e', 'x')
                )
                THEN 'not_managed'
            WHEN EXISTS (
                SELECT 1 FROM pg_catalog.unnest(p.proconfig) AS cfg(setting)
                WHERE pg_catalog.lower(pg_catalog.split_part(cfg.setting, '=', 1)) = 'search_path'
            ) THEN 'configured'
            WHEN pg_catalog.encode(
                pg_catalog.sha256(pg_catalog.convert_to(p.prosrc, 'UTF8')), 'hex'
            ) IS DISTINCT FROM m.digest THEN 'changed_body'
            WHEN ARRAY(
                SELECT CASE
                    WHEN r.relnamespace=p.pronamespace AND r.relpersistence='p'
                        AND r.relkind='r' AND NOT t.tgisinternal AND t.tgnargs=0
                    THEN pg_catalog.format('%I.%I', r.relname, t.tgname)
                    ELSE NULL
                END COLLATE pg_catalog."C"
                FROM pg_catalog.pg_trigger t
                JOIN pg_catalog.pg_class r ON r.oid=t.tgrelid
                WHERE t.tgfoid=p.oid
                ORDER BY 1
            ) IS DISTINCT FROM m.bindings THEN 'changed_bindings'
            ELSE 'pin'
        END AS decision
    FROM managed m
    LEFT JOIN pg_catalog.pg_namespace n ON n.nspname='public'
    LEFT JOIN pg_catalog.pg_proc p
        ON p.pronamespace=n.oid AND p.proname=m.name AND p.pronargs=0
    """


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # ALTER FUNCTION preserves the body, OID, grants and all other settings.
    # No trigger recreation, table locks or changes to the session search path.
    op.execute(f"""
        DO $agenthub_0111$
        DECLARE target record;
        BEGIN
            FOR target IN {preflight_sql()} LOOP
                IF target.decision = 'pin' THEN
                    EXECUTE pg_catalog.format(
                        'ALTER FUNCTION public.%I() SET search_path TO pg_catalog, public, pg_temp',
                        target.name
                    );
                END IF;
            END LOOP;
        END;
        $agenthub_0111$;
    """)


def downgrade() -> None:
    """0110 works with pinned paths. Never reset an operator-owned setting."""
