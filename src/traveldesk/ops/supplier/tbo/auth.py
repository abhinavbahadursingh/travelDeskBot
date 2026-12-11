"""TokenId: one Authenticate per calendar day, shared by every process through the DB.

A row (day, generation) in status "pending" is a lease: the process that inserted it is calling
Authenticate, the others wait for it to turn "ok". The unique (day, generation) constraint is the
lock, so it works the same on SQLite and Postgres. TBO rejecting a token (ErrorCode 6) marks it
"invalid" and the next get() authenticates generation + 1, once, for everyone.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from traveldesk.ops import db as ops_db
from traveldesk.ops.supplier.tbo.config import TboConfig
from traveldesk.ops.supplier.tbo.errors import TboError
from traveldesk.ops.supplier.tbo.models import AuthenticateResponse
from traveldesk.ops.supplier.tbo.store import TboToken
from traveldesk.ops.units import utcnow

log = logging.getLogger("traveldesk.ops.supplier.tbo.auth")


@dataclass(frozen=True)
class Token:
    token_id: str
    day: date
    generation: int
    agency_id: int | None = None
    member_id: int | None = None


class TokenStore:
    def __init__(
        self,
        cfg: TboConfig,
        authenticate: Callable[[], AuthenticateResponse],
        *,
        clock: Callable[[], datetime] = utcnow,
        sleep: Callable[[float], None] = time.sleep,
        lease_s: float = 90.0,
        wait_s: float = 90.0,
    ):
        self.cfg = cfg
        self._authenticate = authenticate
        self._clock = clock
        self._sleep = sleep
        self.lease = timedelta(seconds=lease_s)
        self.wait_s = wait_s
        self._cached: Token | None = None
        self._lock = threading.Lock()  # one authenticating thread per process

    def today(self) -> date:
        return self._clock().astimezone(self.cfg.token_tz).date()

    def get(self) -> Token:
        day = self.today()
        cached = self._cached
        if cached and cached.day == day:
            return cached
        with self._lock:
            return self._get_locked(day)

    def invalidate(self, token_id: str) -> None:
        """TBO said ErrorCode 6 for this token: nobody uses it again."""
        with ops_db.session_scope() as s:
            s.execute(
                update(TboToken)
                .where(TboToken.token_id == token_id, TboToken.status == "ok")
                .values(status="invalid")
            )
        if self._cached and self._cached.token_id == token_id:
            self._cached = None
        log.info("tbo token generation invalidated (ErrorCode 6)")

    # --- internals --------------------------------------------------------------------------

    def _get_locked(self, day: date) -> Token:
        deadline = time.monotonic() + self.wait_s
        while True:
            lease_id = self._ok_or_lease(day)
            if isinstance(lease_id, Token):
                self._cached = lease_id
                return lease_id
            if lease_id is not None:
                token = self._run_authenticate(lease_id, day)
                self._cached = token
                return token
            if time.monotonic() > deadline:
                raise TboError(
                    "timed out waiting for another process to authenticate with TBO", method="Authenticate"
                )
            self._sleep(0.5)

    def _ok_or_lease(self, day: date) -> Token | int | None:
        """A usable token; or the id of a lease row we now own; or None (someone else holds it)."""
        now = self._clock()
        with ops_db.session_scope() as s:
            row = s.scalars(
                select(TboToken).where(TboToken.day == day).order_by(TboToken.generation.desc()).limit(1)
            ).first()
            if row and row.status == "ok" and row.token_id:
                return Token(row.token_id, day, row.generation, row.agency_id, row.member_id)
            if row and row.status == "pending":
                if row.lease_until and row.lease_until > now:
                    return None
                taken = s.execute(  # lease expired (its process died): take it over
                    update(TboToken)
                    .where(
                        TboToken.id == row.id,
                        TboToken.status == "pending",
                        TboToken.lease_until == row.lease_until,
                    )
                    .values(lease_until=now + self.lease)
                ).rowcount
                return row.id if taken == 1 else None
            generation = row.generation + 1 if row else 1
        try:
            with ops_db.session_scope() as s:
                new = TboToken(day=day, generation=generation, status="pending", lease_until=now + self.lease)
                s.add(new)
                s.flush()
                return new.id
        except IntegrityError:
            return None  # another process inserted the same generation first

    def _run_authenticate(self, row_id: int, day: date) -> Token:
        try:
            resp = self._authenticate()
        except BaseException:
            self._release(row_id)
            raise
        if not resp.token_id or resp.error.error_code:
            self._release(row_id)
            raise TboError(
                f"TBO Authenticate failed: {resp.error.error_message or 'no TokenId'}",
                method="Authenticate",
                error_code=resp.error.error_code or None,
            )
        with ops_db.session_scope() as s:
            row = s.get(TboToken, row_id)
            assert row is not None
            row.status = "ok"
            row.token_id = resp.token_id
            row.agency_id = resp.member.agency_id
            row.member_id = resp.member.member_id
            row.lease_until = None
            generation = row.generation
        log.info("tbo authenticated: day=%s generation=%s", day, generation)
        return Token(resp.token_id, day, generation, resp.member.agency_id, resp.member.member_id)

    def _release(self, row_id: int) -> None:
        """Authenticate failed: expire the lease so the next caller tries again at once."""
        with ops_db.session_scope() as s:
            s.execute(update(TboToken).where(TboToken.id == row_id).values(lease_until=self._clock()))
