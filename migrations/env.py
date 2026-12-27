from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from packages.agent_runtime import models as _agent_runtime_models  # noqa: F401
from packages.agent_runtime import run_budget_ledger as _run_budget_ledger  # noqa: F401
from packages.agent_runtime import summary_models as _summary_models  # noqa: F401
from packages.approvals import models as _approval_models  # noqa: F401
from packages.artifacts import models as _artifact_models  # noqa: F401
from packages.control_plane import models as _control_plane_models  # noqa: F401
from packages.control_plane import organization_invitations as _invitations  # noqa: F401
from packages.core.config.settings import get_settings
from packages.core.database import Base
from packages.evaluation import env_registry as _evaluation_env_registry  # noqa: F401
from packages.evaluation import models as _evaluation_models  # noqa: F401
from packages.evaluation.calibration import models as _evaluation_calibration_models  # noqa: F401
from packages.evaluation.evidence import models as _evaluation_evidence_models  # noqa: F401
from packages.evaluation.history import holdout as _evaluation_holdout_models  # noqa: F401
from packages.evaluation.history import models as _evaluation_history_models  # noqa: F401
from packages.evaluation.online import models as _evaluation_online_models  # noqa: F401
from packages.evaluation.policy import models as _evaluation_policy_models  # noqa: F401
from packages.evaluation.scoring import models as _evaluation_scoring_models  # noqa: F401
from packages.feedback import models as _feedback_models  # noqa: F401
from packages.handoffs import models as _handoff_models  # noqa: F401
from packages.knowledge import models as _knowledge_models  # noqa: F401
from packages.mcp import models as _mcp_models  # noqa: F401
from packages.memory import models as _memory_models  # noqa: F401
from packages.model_gateway import models as _model_gateway_models  # noqa: F401
from packages.model_gateway import pilot_budget_models as _pilot_budget_models  # noqa: F401
from packages.observability import metrics_schema as _metrics_schema  # noqa: F401
from packages.threads import coach_models as _coach_models  # noqa: F401
from packages.threads import coach_requests as _coach_requests  # noqa: F401
from packages.threads import models as _thread_models  # noqa: F401
from packages.threads import summary_eligibility as _summary_eligibility  # noqa: F401
from packages.threads import summary_review_models as _summary_review_models  # noqa: F401
from packages.tools import models as _tool_models  # noqa: F401
from packages.voice import models as _voice_models  # noqa: F401
from packages.wiki import models as _wiki_models  # noqa: F401

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata

# A bulk upgrade still commits every revision before the next one starts.
# PostgreSQL rejects ALTER TABLE when an earlier data migration left deferred
# constraint trigger events pending on the same table. Per-revision commits
# isolate those events while keeping each revision internally atomic.
TRANSACTION_PER_MIGRATION = True


def run_migrations_offline() -> None:
    context.configure(
        url=get_settings().database_sync_url,
        target_metadata=target_metadata,
        literal_binds=True,
        transaction_per_migration=TRANSACTION_PER_MIGRATION,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = get_settings().database_sync_url
    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            transaction_per_migration=TRANSACTION_PER_MIGRATION,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
