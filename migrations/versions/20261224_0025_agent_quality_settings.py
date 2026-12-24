"""Store scoped quality settings and revisions per assigned agent."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261224_0025"
down_revision: str | None = "20261020_0024"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "managed_review_gates",
        sa.Column("agent_quality_settings", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("managed_review_gates", "agent_quality_settings")
