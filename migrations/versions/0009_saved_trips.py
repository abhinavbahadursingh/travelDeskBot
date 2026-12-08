"""Saved & shared trips: ops_trips, members, items, votes, comments, share links

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:

    op.create_table(
        "ops_trips",
        sa.Column("id", sa.String(length=24), nullable=False),
        sa.Column("owner_id", sa.String(length=32), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("destination", sa.String(length=120), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=True),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "draft",
                "planning",
                "booked",
                name="trip_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("source_ref", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ops_trips")),
    )
    with op.batch_alter_table("ops_trips", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_ops_trips_owner_id"), ["owner_id"], unique=False)

    op.create_table(
        "ops_share_links",
        sa.Column("token", sa.String(length=64), nullable=False),
        sa.Column("trip_id", sa.String(length=24), nullable=False),
        sa.Column(
            "role",
            sa.Enum(
                "owner",
                "editor",
                "viewer",
                name="share_link_role",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("created_by", sa.String(length=32), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("max_uses", sa.Integer(), nullable=True),
        sa.Column("uses", sa.Integer(), nullable=False),
        sa.Column("revoked", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "max_uses IS NULL OR max_uses >= 1", name=op.f("ck_ops_share_links_max_uses_positive")
        ),
        sa.ForeignKeyConstraint(
            ["trip_id"],
            ["ops_trips.id"],
            name=op.f("fk_ops_share_links_trip_id_ops_trips"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("token", name=op.f("pk_ops_share_links")),
    )
    with op.batch_alter_table("ops_share_links", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_ops_share_links_trip_id"), ["trip_id"], unique=False)

    op.create_table(
        "ops_trip_items",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("trip_id", sa.String(length=24), nullable=False),
        sa.Column(
            "type",
            sa.Enum(
                "flight",
                "hotel",
                "activity",
                "note",
                name="trip_item_type",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("day", sa.Integer(), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "suggested",
                "approved",
                "booked",
                name="trip_item_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("added_by", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "day IS NULL OR (day >= 1 AND day <= 366)", name=op.f("ck_ops_trip_items_day_range")
        ),
        sa.ForeignKeyConstraint(
            ["trip_id"],
            ["ops_trips.id"],
            name=op.f("fk_ops_trip_items_trip_id_ops_trips"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ops_trip_items")),
    )
    with op.batch_alter_table("ops_trip_items", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_ops_trip_items_trip_id"), ["trip_id"], unique=False)

    op.create_table(
        "ops_trip_members",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("trip_id", sa.String(length=24), nullable=False),
        sa.Column("user_id", sa.String(length=32), nullable=True),
        sa.Column("invite_contact", sa.String(length=320), nullable=True),
        sa.Column(
            "role",
            sa.Enum(
                "owner",
                "editor",
                "viewer",
                name="trip_role",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "invited",
                "joined",
                name="trip_member_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["trip_id"],
            ["ops_trips.id"],
            name=op.f("fk_ops_trip_members_trip_id_ops_trips"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ops_trip_members")),
        sa.UniqueConstraint("trip_id", "user_id", name="uq_ops_trip_members_trip_user"),
    )
    with op.batch_alter_table("ops_trip_members", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_ops_trip_members_trip_id"), ["trip_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_ops_trip_members_user_id"), ["user_id"], unique=False)

    op.create_table(
        "ops_trip_comments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("trip_id", sa.String(length=24), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.String(length=32), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["ops_trip_items.id"],
            name=op.f("fk_ops_trip_comments_item_id_ops_trip_items"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["trip_id"],
            ["ops_trips.id"],
            name=op.f("fk_ops_trip_comments_trip_id_ops_trips"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ops_trip_comments")),
    )
    with op.batch_alter_table("ops_trip_comments", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_ops_trip_comments_trip_id"), ["trip_id"], unique=False)

    op.create_table(
        "ops_trip_votes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.String(length=32), nullable=False),
        sa.Column("vote", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("vote IN (-1, 1)", name=op.f("ck_ops_trip_votes_vote_value")),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["ops_trip_items.id"],
            name=op.f("fk_ops_trip_votes_item_id_ops_trip_items"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ops_trip_votes")),
        sa.UniqueConstraint("item_id", "user_id", name="uq_ops_trip_votes_item_user"),
    )
    with op.batch_alter_table("ops_trip_votes", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_ops_trip_votes_item_id"), ["item_id"], unique=False)


def downgrade() -> None:

    with op.batch_alter_table("ops_trip_votes", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_ops_trip_votes_item_id"))

    op.drop_table("ops_trip_votes")
    with op.batch_alter_table("ops_trip_comments", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_ops_trip_comments_trip_id"))

    op.drop_table("ops_trip_comments")
    with op.batch_alter_table("ops_trip_members", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_ops_trip_members_user_id"))
        batch_op.drop_index(batch_op.f("ix_ops_trip_members_trip_id"))

    op.drop_table("ops_trip_members")
    with op.batch_alter_table("ops_trip_items", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_ops_trip_items_trip_id"))

    op.drop_table("ops_trip_items")
    with op.batch_alter_table("ops_share_links", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_ops_share_links_trip_id"))

    op.drop_table("ops_share_links")
    with op.batch_alter_table("ops_trips", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_ops_trips_owner_id"))

    op.drop_table("ops_trips")
