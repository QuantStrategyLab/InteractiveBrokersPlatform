"""Limit prices for pilot orders. Both sides size at the buy limit."""

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError, PilotQuote

from .v2_pilot_config import DELAYED


def limit_price(quote: PilotQuote, side: str = "buy") -> Decimal:
    if quote.ask is None:
        raise PilotLimitError("PILOT_QUOTE_INVALID")
    if quote.source != DELAYED:
        return quote.ask if side == "buy" else quote.bid
    if side == "buy":
        return (quote.ask * Decimal("1.01")).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    return (quote.bid * Decimal("0.99")).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
