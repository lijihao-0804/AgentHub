"""Finish the staged workspace guard and align blind reviews with its parent.

The owner installs policies but does not provision roles or grant extra rights.
A partially activated parent is an error. Keep this table list immutable.
"""

from alembic import op

revision = "0110_workspace_guards"
down_revision = "0109_org_invites"
branch_labels = None
depends_on = None

EXTRA = (
    "agent_knowledge_bindings",
    "agent_release_transitions",
    "agent_run_events",
    "agent_run_retention_archives",
    "agent_threads",
    "agent_tools",
    "agent_versions",
    "agent_wiki_bindings",
    "agents",
    "approval_preferences",
    "artifacts",
    "case_budget_accounts",
    "case_budget_response_observations",
    "case_budget_run_bindings",
    "customers",
    "document_chunks",
    "document_revisions",
    "document_vector_cache",
    "handoff_cases",
    "ingestion_jobs",
    "knowledge_bases",
    "knowledge_snapshot_items",
    "knowledge_snapshots",
    "mcp_connections",
    "memory_contributions",
    "memory_extraction_jobs",
    "model_profiles",
    "personal_approval_runs",
    "pricing_snapshots",
    "provider_credentials",
    "run_budget_accounts",
    "run_budget_attempts",
    "run_feedback",
    "run_steps",
    "summary_review_excerpts",
    "summary_review_job_bindings",
    "summary_review_records",
    "summary_review_sources",
    "support_pilot_budgets",
    "support_pilot_receipts",
    "support_pilot_runs",
    "thread_summary_artifacts",
    "thread_summary_dispatches",
    "thread_summary_eligibility_records",
    "thread_summary_job_sources",
    "thread_summary_jobs",
    "thread_summary_responses",
    "thread_turns",
    "tickets",
    "tool_revisions",
    "tools",
    "wiki_compilations",
    "wiki_extractions",
    "wiki_pages",
    "wiki_source_revocations",
)
BOOTSTRAP = ("workspace_memberships", "audit_logs")
_GUARD = """
  current_user IN ('agenthub_control', 'agenthub_worker')
  OR (current_user = 'agenthub_workspace'
      AND workspace_id = CAST(NULLIF(current_setting('app.workspace_id', true), '') AS uuid))
"""
# Membership reads precede data-plane admission. The control path can resolve
# the caller's own row or administer a workspace it has already authorized.
_UNSCOPED = """current_user = 'agenthub_workspace'
  AND nullif(current_setting('app.workspace_id', true), '') IS NULL"""
_PRINCIPAL = "nullif(current_setting('app.principal_id', true), '')::uuid"
_MANAGEMENT = f"""
  ({_UNSCOPED} AND {_PRINCIPAL} IS NOT NULL AND (
    workspace_id = nullif(current_setting('app.member_workspace', true), '')::uuid
    OR EXISTS (
      SELECT FROM workspaces w JOIN organization_memberships om
      ON om.organization_id=w.organization_id
      WHERE w.id=workspace_memberships.workspace_id
        AND om.user_id={_PRINCIPAL} AND om.role IN ('OWNER','ADMIN')
    )
  ))
"""
# Do not let a SELECT for pre-auth membership resolution authorize a mutation.
_READ = f"({_GUARD}) OR {_MANAGEMENT} OR ({_UNSCOPED} AND user_id={_PRINCIPAL})"
_MUTATE = f"({_GUARD}) OR {_MANAGEMENT}"


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    for table in (*EXTRA, *BOOTSTRAP):
        op.execute(f"""
          DO $$ BEGIN
          IF EXISTS(SELECT FROM pg_policy WHERE polrelid='{table}'::regclass)
             OR EXISTS(SELECT FROM pg_class WHERE oid='{table}'::regclass
                       AND (relrowsecurity OR relforcerowsecurity))
          THEN RAISE EXCEPTION 'Unexpected row policy on {table}'; END IF;
          END $$""")
        using = check = _GUARD
        if table == "workspace_memberships":
            using, check = _READ, _MUTATE
            # UPDATE uses the ALL policy's WITH CHECK. Its USING must permit
            # locking the principal's own row while authorizing an admin.
            op.execute(f"""CREATE POLICY ah_delete ON workspace_memberships
                    AS RESTRICTIVE FOR DELETE USING ({_MUTATE})""")
        elif table == "audit_logs":
            # Unscoped auth and denials append logs before admission. Never
            # grant a workspace role unscoped SELECT, UPDATE or DELETE.
            check = f"({_GUARD}) OR ({_UNSCOPED})"
            op.execute(f"""CREATE POLICY ah_update ON audit_logs AS RESTRICTIVE
                FOR UPDATE USING ({_GUARD}) WITH CHECK ({_GUARD})""")
        op.execute(f"""CREATE POLICY ah_access ON {table} FOR ALL
            USING (current_user IN ('agenthub_workspace','agenthub_worker','agenthub_control'))""")
        op.execute(f"""CREATE POLICY ah_workspace ON {table} AS RESTRICTIVE FOR ALL
            USING ({using}) WITH CHECK ({check})""")
        if table in BOOTSTRAP:
            op.execute(f"""
              DO $$ DECLARE marker text;
              BEGIN
                SELECT md5(pg_get_expr(polqual,polrelid) || '|' ||
                           pg_get_expr(polwithcheck,polrelid))
                  INTO STRICT marker FROM pg_policy
                  WHERE polrelid='{table}'::regclass AND polname='ah_workspace';
                EXECUTE format('COMMENT ON POLICY ah_workspace ON {table} IS %L',marker);
              END $$""")
    # Include 0098 even when an older switch left it in the opposite state.
    for table in (*EXTRA, *BOOTSTRAP, "evaluation_run_blind_reviews"):
        op.execute(f"""
          DO $$ DECLARE parent pg_class%ROWTYPE; BEGIN
          SELECT * INTO STRICT parent FROM pg_class WHERE oid='agent_runs'::regclass;
          IF parent.relrowsecurity <> parent.relforcerowsecurity THEN
              RAISE EXCEPTION 'Partial activation of workspace policies';
          ELSIF parent.relrowsecurity THEN
              ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
              ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
          ELSE
              ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY;
              ALTER TABLE {table} DISABLE ROW LEVEL SECURITY;
          END IF;
          END $$""")


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("DROP POLICY ah_update ON audit_logs")
    op.execute("DROP POLICY ah_delete ON workspace_memberships")
    for table in reversed((*EXTRA, *BOOTSTRAP)):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY ah_workspace ON {table}")
        op.execute(f"DROP POLICY ah_access ON {table}")
