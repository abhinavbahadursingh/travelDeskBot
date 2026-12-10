"""TBO Hotel API supplier — stub until credentials arrive.

Same interface as LetsFGHotels (hotel_base.HotelSupplier), so switching is a
HOTEL_SUPPLIER=tbo env change once these are implemented.

TODO(TBO hotels):
- Credentials: the Hotel API has its own username/password, separate from Air
  (OpsSettings.tbo_hotel_username / tbo_hotel_password, tbo_hotel_base_url, tbo_env).
- City list: TBO's city codes come from its static data (country list → city list). Cache
  them and map a place name to a City in find_city(); no per-call lookup.
- search(): Search by city code, dates and rooms (PaxRooms). Map each hotel's rooms to
  RoomRate (total for the whole stay and every room, in INR paise; keep the BookingCode in raw).
- book(): PreBook first (confirms the price and the cancellation policy; a change →
  "price_changed" with new_total_paise), then Book against the prepaid agency wallet
  (payment_mode "wallet"; check wallet_balance_paise first). Same idempotency_key twice must
  never book twice — check by our reference before calling Book again.
- Invoice / GSTIN: TBO returns the invoice number and the GSTIN it billed; put them on
  HotelBookingResult (invoice_no, invoice_amount_paise, gst_no) for the ops ledger.
- get_booking(): GetBookingDetail → confirmation number and status.
- cancel(): Cancel, then poll for the refund; CancelResult(pending=True) until it settles.
"""

from __future__ import annotations

from traveldesk.ops.supplier.base import CancelResult
from traveldesk.ops.supplier.hotel_base import (
    City,
    HotelBookingRequest,
    HotelBookingResult,
    HotelQuery,
    HotelSearchResult,
)

_MSG = "TBO Hotel API is not integrated yet (no credentials). See TODO(TBO hotels) in traveldesk/ops/supplier/tbo_hotels.py."


class TBOHotels:
    name = "tbo"
    payment_mode = "wallet"

    def wallet_balance_paise(self, *, trace_id: str) -> int:
        raise NotImplementedError(_MSG)

    def find_city(self, name: str, *, trace_id: str) -> City | None:
        raise NotImplementedError(_MSG)

    def search(self, q: HotelQuery, *, trace_id: str) -> HotelSearchResult:
        raise NotImplementedError(_MSG)

    def book(self, req: HotelBookingRequest, *, trace_id: str) -> HotelBookingResult:
        raise NotImplementedError(_MSG)

    def get_booking(self, supplier_ref: str, *, trace_id: str) -> HotelBookingResult:
        raise NotImplementedError(_MSG)

    def cancel(self, supplier_ref: str, *, trace_id: str) -> CancelResult:
        raise NotImplementedError(_MSG)
