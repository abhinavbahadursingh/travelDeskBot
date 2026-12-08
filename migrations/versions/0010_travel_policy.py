"""Travel policy: ops_policies (versioned), ops_policy_rules, ops_policy_decisions

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | Sequence[str] | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ops_policies",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("org_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(length=16), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("settings", sa.JSON(), nullable=False),
        sa.Column("note", sa.String(length=300), nullable=False),
        sa.Column("created_by", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ops_policies")),
        sa.UniqueConstraint("org_id", "version", name="uq_ops_policies_org_version"),
    )
    with op.batch_alter_table("ops_policies", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_ops_policies_org_id"), ["org_id"], unique=False)

    op.create_table(
        "ops_policy_decisions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ref_type", sa.String(length=16), nullable=False),
        sa.Column("ref_id", sa.String(length=64), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("user_id", sa.String(length=32), nullable=False),
        sa.Column("grade", sa.String(length=40), nullable=False),
        sa.Column("policy_id", sa.Integer(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=True),
        sa.Column("mode", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=8), nullable=False),
        sa.Column("violations", sa.JSON(), nullable=False),
        sa.Column("unchecked", sa.JSON(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("excess_inr", sa.BigInteger(), nullable=False),
        sa.Column("summary", sa.String(length=300), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["policy_id"], ["ops_policies.id"], name=op.f("fk_ops_policy_decisions_policy_id_ops_policies")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ops_policy_decisions")),
    )
    with op.batch_alter_table("ops_policy_decisions", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_ops_policy_decisions_created_at"), ["created_at"], unique=False)
        batch_op.create_index(batch_op.f("ix_ops_policy_decisions_ref_id"), ["ref_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_ops_policy_decisions_user_id"), ["user_id"], unique=False)

    op.create_table(
        "ops_policy_rules",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("policy_id", sa.Integer(), nullable=False),
        sa.Column("grade", sa.String(length=40), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("rules", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["policy_id"],
            ["ops_policies.id"],
            name=op.f("fk_ops_policy_rules_policy_id_ops_policies"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ops_policy_rules")),
        sa.UniqueConstraint("policy_id", "grade", "kind", name="uq_ops_policy_rules_grade_kind"),
    )
    with op.batch_alter_table("ops_policy_rules", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_ops_policy_rules_policy_id"), ["policy_id"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("ops_policy_rules", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_ops_policy_rules_policy_id"))

    op.drop_table("ops_policy_rules")
    with op.batch_alter_table("ops_policy_decisions", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_ops_policy_decisions_user_id"))
        batch_op.drop_index(batch_op.f("ix_ops_policy_decisions_ref_id"))
        batch_op.drop_index(batch_op.f("ix_ops_policy_decisions_created_at"))

    op.drop_table("ops_policy_decisions")
    with op.batch_alter_table("ops_policies", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_ops_policies_org_id"))

    op.drop_table("ops_policies")
