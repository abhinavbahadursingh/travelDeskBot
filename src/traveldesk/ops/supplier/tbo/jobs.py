"""Scheduler jobs for TBO flights (registered in ops/scheduler.py).

tbo_reconcile (every minute): settle HOLDING/TICKETING sessions whose worker died, and release
unpaid holds before their LastTicketDate. tbo_sectors (daily): refresh GetAirlineSectorList.
Both do nothing until TBO credentials are configured.
"""

from __future__ import annotations

import logging

from traveldesk.ops.notify import Notifier
from traveldesk.ops.settings import OpsSettings
from traveldesk.ops.supplier.tbo import config as tbo_config

log = logging.getLogger("traveldesk.ops.supplier.tbo.jobs")


def configured(settings: OpsSettings) -> bool:
    try:
        return not tbo_config.load(settings).missing()
    except Exception:  # noqa: BLE001 — e.g. prod refused: not configured for this process
        return False


def reconcile_job(settings: OpsSettings, notifier: Notifier) -> dict:
    if not configured(settings):
        return {}
    from traveldesk.ops.supplier.tbo.provider import build

    provider = build(settings, notifier=notifier)
    out = provider.booking.sweep()
    out.update(provider.post.release_due_holds())
    if any(out.values()):
        log.info("tbo_reconcile: %s", out)
    return out


def sectors_job(settings: OpsSettings) -> None:
    if not configured(settings):
        return
    from traveldesk.ops.supplier.tbo.provider import build

    build(settings).search_service.sectors.ensure_fresh()
