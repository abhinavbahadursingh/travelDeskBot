"""TBO errors. All are SupplierErrors, so existing callers handle them like any supplier failure."""

from __future__ import annotations

from traveldesk.ops.supplier.base import SupplierError


class TboError(SupplierError):
    """TBO answered with an Error (error_code ≠ 0) or an unusable body."""

    def __init__(
        self, message: str, *, method: str = "", error_code: int | None = None, retryable: bool = False
    ):
        super().__init__(message, code="tbo_error", retryable=retryable)
        self.method = method
        self.error_code = error_code


class TboConfigError(SupplierError):
    """Missing credentials/URLs, or a refused environment (prod without TBO_ALLOW_PROD)."""

    def __init__(self, message: str):
        super().__init__(message, code="not_configured")


class TboTransportError(SupplierError):
    """No answer: timeout or network error. For Book/Ticket the booking may still exist on TBO's
    side, so the caller reconciles with GetBookingDetails and never retries."""

    def __init__(self, message: str, *, method: str = "", timeout: bool = False):
        super().__init__(message, code="timeout" if timeout else "network", retryable=False)
        self.method = method
        self.timeout = timeout
