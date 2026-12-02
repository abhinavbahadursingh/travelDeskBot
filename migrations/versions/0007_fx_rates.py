"""Non-INR bookings: original currency/amount and FX rate on ops_bookings; ops_fx_rates cache

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = [
    ("original_currency", sa.String(length=3)),
    ("original_amount", sa.Numeric(14, 3)),
    ("fx_rate", sa.Numeric(18, 8)),
    ("fx_rate_date", sa.Date()),
]


def upgrade() -> None:
    with op.batch_alter_table("ops_bookings", schema=None) as batch_op:
        for name, type_ in COLUMNS:
            batch_op.add_column(sa.Column(name, type_, nullable=True))
    op.create_table(
        "ops_fx_rates",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("on_date", sa.Date(), nullable=False),
        sa.Column("rate", sa.Numeric(18, 8), nullable=False),
        sa.Column("rate_date", sa.Date(), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ops_fx_rates")),
        sa.UniqueConstraint("currency", "on_date", name="uq_ops_fx_rates_currency_date"),
    )


def downgrade() -> None:
    op.drop_table("ops_fx_rates")
    with op.batch_alter_table("ops_bookings", schema=None) as batch_op:
        for name, _ in reversed(COLUMNS):
            batch_op.drop_column(name)
