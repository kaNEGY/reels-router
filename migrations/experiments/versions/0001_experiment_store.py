"""Эксперименты и результаты оценки в общей схеме reels_router."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS reels_router")
    op.create_table(
        "experiments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("model_id", sa.String()),
        sa.Column("dataset_version", sa.String(100), nullable=False),
        sa.Column("dataset_sha256", sa.String()),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("config", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("owner_id", sa.String()),
        sa.CheckConstraint(
            "(source = 'imported' AND owner_id IS NULL) OR "
            "(source = 'run' AND owner_id IS NOT NULL AND owner_id <> '')",
            name="ck_experiments_owner",
        ),
        schema="reels_router",
    )
    op.create_index(
        "ix_experiments_created_at_id", "experiments", ["created_at", "id"], schema="reels_router",
    )
    op.create_table(
        "experiment_metrics",
        sa.Column("experiment_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("split", sa.String(), nullable=False),
        sa.Column("value", sa.Double(), nullable=False),
        sa.Column("unit", sa.String(), nullable=False),
        sa.Column("sample_size", sa.BigInteger()),
        sa.CheckConstraint("sample_size >= 0", name="ck_metrics_sample_size"),
        sa.ForeignKeyConstraint(["experiment_id"], ["reels_router.experiments.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("experiment_id", "name", "split"),
        schema="reels_router",
    )


def downgrade() -> None:
    op.drop_table("experiment_metrics", schema="reels_router")
    op.drop_table("experiments", schema="reels_router")
