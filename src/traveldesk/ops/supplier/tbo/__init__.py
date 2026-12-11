"""TBO Universal Air API (flights). See docs/tbo/ and models.py (the only file with wire names).

FlightProvider (multi-step booking): tbo.provider.build(). Supplier adapter: TBOSupplier.
"""

from traveldesk.ops.supplier.tbo.supplier import TBOSupplier

__all__ = ["TBOSupplier"]
