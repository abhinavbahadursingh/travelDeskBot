"""Travel policy tables (migration 0010).

ops_policies          one row per version. Saving a change adds a row with version + 1; an old
                      version is never changed. The live policy of an org is its highest
                      version with active = true. Mode and settings live on the version.
ops_policy_rules      the rules of one version: one row per (grade, kind), rules as JSON.
ops_policy_decisions  one row per booking checked against the policy: what was decided, under
                      which version, and the reason the traveller gave.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from traveldesk.ops.models import Base, UTCDateTime
from traveldesk.ops.units import utcnow

MODES = ("off", "warn", "require_reason", "block")
KINDS = ("flight", "hotel")
STATUSES = ("in", "out", "unknown")


class Policy(Base):
    __tablename__ = "ops_policies"
    __table_args__ = (UniqueConstraint("org_id", "version", name="uq_ops_policies_org_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    org_id: Mapped[int] = mapped_column(Integer, default=1, index=True)  # one org for now
    name: Mapped[str] = mapped_column(String(120), default="Travel policy")
    version: Mapped[int] = mapped_column(Integer)
    mode: Mapped[str] = mapped_column(String(16), default="require_reason")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # {"short_haul_km": 1000, "city_tiers": {"mumbai": 1, ...}}
    settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    note: Mapped[str] = mapped_column(String(300), default="")  # what changed, as the admin said
    created_by: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    rules: Mapped[list[PolicyRule]] = relationship(
        back_populates="policy", cascade="all, delete-orphan", order_by="PolicyRule.id"
    )


class PolicyRule(Base):
    __tablename__ = "ops_policy_rules"
    __table_args__ = (UniqueConstraint("policy_id", "grade", "kind", name="uq_ops_policy_rules_grade_kind"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    policy_id: Mapped[int] = mapped_column(ForeignKey("ops_policies.id", ondelete="CASCADE"), index=True)
    grade: Mapped[str] = mapped_column(String(40), default="default")
    kind: Mapped[str] = mapped_column(String(16))  # flight | hotel
    rules: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    policy: Mapped[Policy] = relationship(back_populates="rules")


class PolicyDecision(Base):
    __tablename__ = "ops_policy_decisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # What was booked: ("booking", "<bookings row id>") or ("plan_stay", "<planner trip id>").
    ref_type: Mapped[str] = mapped_column(String(16))
    ref_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # flight | hotel
    user_id: Mapped[str] = mapped_column(String(32), index=True)
    grade: Mapped[str] = mapped_column(String(40), default="default")
    policy_id: Mapped[int | None] = mapped_column(ForeignKey("ops_policies.id"))
    version: Mapped[int | None] = mapped_column(Integer)
    mode: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(8))  # in | out | unknown
    violations: Mapped[list[Any]] = mapped_column(JSON, default=list)
    unchecked: Mapped[list[Any]] = mapped_column(JSON, default=list)
    reason: Mapped[str | None] = mapped_column(Text)
    # Spent over the caps on this booking, in whole rupees (fare and room-rate rules only).
    excess_inr: Mapped[int] = mapped_column(BigInteger, default=0)
    summary: Mapped[str] = mapped_column(String(300), default="")  # "IndiGo DEL → BOM 12 Jan"
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
