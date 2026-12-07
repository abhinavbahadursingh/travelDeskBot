"""Holiday and pilgrimage packages (ops_packages): curated planner requests, no prices

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ops_packages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(length=80), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("destination", sa.String(length=120), nullable=False),
        sa.Column(
            "type",
            sa.Enum(
                "holiday",
                "pilgrimage",
                name="package_type",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("tags", sa.JSON(), nullable=False),
        sa.Column("nights", sa.Integer(), nullable=False),
        sa.Column("best_months", sa.JSON(), nullable=False),
        sa.Column("seasonal_open", sa.Date(), nullable=True),
        sa.Column("seasonal_close", sa.Date(), nullable=True),
        sa.Column("planner_request", sa.Text(), nullable=False),
        sa.Column("planner_settings", sa.JSON(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("nights >= 1 AND nights <= 60", name=op.f("ck_ops_packages_nights_range")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ops_packages")),
        sa.UniqueConstraint("slug", name=op.f("uq_ops_packages_slug")),
    )
    with op.batch_alter_table("ops_packages", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_ops_packages_destination"), ["destination"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("ops_packages", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_ops_packages_destination"))
    op.drop_table("ops_packages")
