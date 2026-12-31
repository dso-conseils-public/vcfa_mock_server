"""Initial schema of the mock 0.1.0.

Replaces revisions 0001 to 0004: databases on those revisions must be recreated.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0100_mock_initial"
down_revision = None
branch_labels = None
depends_on = None


def _payload_table(name: str) -> None:
    op.create_table(
        name,
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("payload", JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )


def upgrade() -> None:
    for name in ("deployments", "resources", "requests", "projects"):
        _payload_table(name)
    op.execute("CREATE INDEX requests_deployment_id_idx ON requests ((payload->>'deploymentId'))")
    op.execute("CREATE INDEX requests_status_idx ON requests ((payload->>'status'))")
    op.create_table(
        "vro_objects",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("payload", JSONB(astext_type=sa.Text()), nullable=False),
    )
    op.create_table(
        "simulation_state",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("next_event_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "simulation_operations",
        sa.Column("request_id", sa.String(), primary_key=True),
        sa.Column("deployment_id", sa.String(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_simulation_operations_deployment_id", "simulation_operations", ["deployment_id"])
    op.create_index("ix_simulation_operations_due_at", "simulation_operations", ["due_at"])
    op.create_table(
        "fixture_state",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("profile", sa.String(), nullable=False),
    )


def downgrade() -> None:
    for name in (
        "fixture_state", "simulation_operations", "simulation_state", "vro_objects",
        "projects", "requests", "resources", "deployments",
    ):
        op.drop_table(name)
