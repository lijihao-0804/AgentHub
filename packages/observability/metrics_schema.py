"""PostgreSQL hourly rollup metadata. Migrations own RLS and invalidation triggers."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY

from packages.core.database import Base

# 0094 has no primary key. The nullable grouping columns identify even empty hours.
run_metrics_hourly = sa.Table(
    "run_metrics_hourly",
    Base.metadata,
    sa.Column(
        "workspace_id", sa.Uuid, sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    ),
    sa.Column("hour_start", sa.DateTime(timezone=True), nullable=False),
    sa.Column("agent_version_id", sa.Uuid),
    sa.Column("currency", sa.String(3)),
    sa.Column("failure_code", sa.Text),
    sa.Column("runs", sa.BigInteger, nullable=False),
    sa.Column("succeeded", sa.BigInteger, nullable=False),
    sa.Column("failed", sa.BigInteger, nullable=False),
    sa.Column("cancelled", sa.BigInteger, nullable=False),
    sa.Column("needs_attention", sa.BigInteger, nullable=False),
    sa.Column("durations", ARRAY(sa.Numeric)),
    sa.Column("tokens", sa.BigInteger),
    sa.Column("token_count", sa.BigInteger, nullable=False),
    sa.Column("input_tokens", sa.BigInteger),
    sa.Column("input_count", sa.BigInteger, nullable=False),
    sa.Column("output_tokens", sa.BigInteger),
    sa.Column("output_count", sa.BigInteger, nullable=False),
    sa.Column("cached_tokens", sa.BigInteger),
    sa.Column("cached_count", sa.BigInteger, nullable=False),
    sa.Column("cache_hits", sa.BigInteger),
    sa.Column("cache_prompt", sa.BigInteger),
    sa.Column("cache_samples", sa.BigInteger, nullable=False),
    sa.Column("cost", sa.Numeric),
    sa.Column("cost_count", sa.BigInteger, nullable=False),
    sa.Column("successful_cost", sa.Numeric),
    sa.Column("successful_cost_count", sa.BigInteger, nullable=False),
    sa.Column("estimated_count", sa.BigInteger, nullable=False),
    sa.Column("exact_count", sa.BigInteger, nullable=False),
    sa.CheckConstraint("(runs = 0) = (agent_version_id IS NULL)"),
    sa.Index(
        "ix_run_metrics_hourly_workspace_hour",
        "workspace_id",
        "hour_start",
        "agent_version_id",
        "currency",
        "failure_code",
        unique=True,
        postgresql_nulls_not_distinct=True,
    ),
)
