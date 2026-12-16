"""Add attendance events and attendance entries.

Revision ID: 023_attendance_tracking
Revises: 022_data_consistency
Create Date: 2026-11-26
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "023_attendance_tracking"
down_revision: str | None = "022_data_consistency"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "attendance_events" in tables and "attendance_entries" in tables:
        return

    op.create_table(
        "attendance_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "workspace_id",
            sa.Integer(),
            sa.ForeignKey("workspaces.id"),
            nullable=False,
        ),
        sa.Column("source_channel_id", sa.String(length=100), nullable=False),
        sa.Column("source_message_ts", sa.String(length=32), nullable=False),
        sa.Column("event_date", sa.DateTime(), nullable=False),
        sa.Column("ao_name", sa.String(length=200), nullable=True),
        sa.Column(
            "event_type",
            sa.String(length=20),
            nullable=False,
            server_default="local",
        ),
        sa.Column("q_slack_user_id", sa.String(length=100), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "source_channel_id",
            "source_message_ts",
            name="uq_attendance_events_source",
        ),
    )

    op.create_table(
        "attendance_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "attendance_event_id",
            sa.Integer(),
            sa.ForeignKey("attendance_events.id"),
            nullable=False,
        ),
        sa.Column(
            "workspace_id",
            sa.Integer(),
            sa.ForeignKey("workspaces.id"),
            nullable=False,
        ),
        sa.Column("slack_user_id", sa.String(length=100), nullable=False),
        sa.Column("display_name", sa.String(length=200), nullable=True),
        sa.Column(
            "is_q",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.UniqueConstraint(
            "attendance_event_id",
            "slack_user_id",
            name="uq_attendance_entries_event_user",
        ),
    )


def downgrade() -> None:
    op.drop_table("attendance_entries")
    op.drop_table("attendance_events")
