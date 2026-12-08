"""Order schema, validation and JSON loading.

Constructing an ``Order`` never validates it: a malformed order must still flow
through ``evaluate()`` and come out as a BLOCK verdict carrying its id. The
``malformed`` rule calls ``validate_order``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from .fingerprint import SCALE as MAX_DECIMAL_PLACES
from .fingerprint import FingerprintError, canonical_decimal

SIDES = ("buy", "sell")
ORDER_TYPES = ("market", "limit")
TIME_IN_FORCE = ("gtc", "ioc", "fok")

DECIMAL_FIELDS = ("quantity", "notional", "limit_price", "leverage")


@dataclass(frozen=True)
class Order:
    id: str
    venue: str
    symbol: str
    side: str
    order_type: str
    quantity: Decimal
    notional: Decimal
    limit_price: Decimal | None
    leverage: Decimal = Decimal("1")
    reduce_only: bool = False
    time_in_force: str = "gtc"
    strategy_id: str = ""
    proposed_at: datetime | None = None
    metadata: dict = field(default_factory=dict, compare=False, hash=False)

    @property
    def canonical_venue(self) -> str:
        return self.venue.strip().lower() if isinstance(self.venue, str) else ""

    @property
    def canonical_symbol(self) -> str:
        return self.symbol.strip().upper() if isinstance(self.symbol, str) else ""

    @property
    def key(self) -> str:
        """Position / mark key: ``venue:SYMBOL``."""
        return f"{self.canonical_venue}:{self.canonical_symbol}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "venue": self.venue,
            "symbol": self.symbol,
            "side": self.side,
            "order_type": self.order_type,
            "quantity": _dec_out(self.quantity),
            "notional": _dec_out(self.notional),
            "limit_price": _dec_out(self.limit_price),
            "leverage": _dec_out(self.leverage),
            "reduce_only": self.reduce_only,
            "time_in_force": self.time_in_force,
            "strategy_id": self.strategy_id,
            "proposed_at": self.proposed_at.isoformat() if isinstance(self.proposed_at, datetime) else self.proposed_at,
            "metadata": self.metadata,
        }


def _dec_out(v: Any) -> Any:
    if isinstance(v, Decimal):
        return str(v)
    return v


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


def decimal_problem(name: str, value: Any, *, positive: bool = True) -> str | None:
    """Return a ``field: problem`` string, or None if ``value`` is a clean Decimal."""
    try:
        canonical_decimal(value, name)
    except FingerprintError as e:
        return str(e)
    if positive and value <= 0:
        return f"{name}: must be > 0"
    return None


def validate_order(order: Any, known_venues: frozenset[str] | set[str] | None = None) -> list[str]:
    """Return every schema problem as ``field: problem``. Empty list means valid."""
    if not isinstance(order, Order):
        return [f"order: must be Order, got {type(order).__name__}"]
    problems: list[str] = []

    if not isinstance(order.id, str) or not order.id.strip():
        problems.append("id: must be a non-empty string")
    if not isinstance(order.venue, str) or not order.venue.strip():
        problems.append("venue: must be a non-empty string")
    elif known_venues is not None and order.canonical_venue not in known_venues:
        problems.append(f"venue: unknown venue '{order.canonical_venue}'")
    if not isinstance(order.symbol, str) or not order.symbol.strip():
        problems.append("symbol: must be a non-empty string")
    if order.side not in SIDES:
        problems.append(f"side: must be one of {list(SIDES)}")
    if order.order_type not in ORDER_TYPES:
        problems.append(f"order_type: must be one of {list(ORDER_TYPES)}")

    for name in ("quantity", "notional"):
        p = decimal_problem(name, getattr(order, name))
        if p:
            problems.append(p)

    if order.order_type == "limit":
        if order.limit_price is None:
            problems.append("limit_price: limit order requires limit_price")
        else:
            p = decimal_problem("limit_price", order.limit_price)
            if p:
                problems.append(p)
    elif order.order_type == "market" and order.limit_price is not None:
        problems.append("limit_price: market order must not have limit_price")

    p = decimal_problem("leverage", order.leverage)
    if p:
        problems.append(p)
    elif order.leverage < 1:
        problems.append("leverage: must be >= 1")

    if not isinstance(order.reduce_only, bool):
        problems.append(f"reduce_only: must be bool, got {type(order.reduce_only).__name__}")
    if order.time_in_force not in TIME_IN_FORCE:
        problems.append(f"time_in_force: must be one of {list(TIME_IN_FORCE)}")
    if not isinstance(order.strategy_id, str) or not order.strategy_id.strip():
        problems.append("strategy_id: must be a non-empty string")
    if not isinstance(order.proposed_at, datetime):
        problems.append("proposed_at: must be a datetime")
    elif order.proposed_at.tzinfo is None or order.proposed_at.utcoffset() is None:
        problems.append("proposed_at: must be timezone-aware")
    if not isinstance(order.metadata, dict):
        problems.append("metadata: must be a dict")
    return problems


# --------------------------------------------------------------------------- #
# JSON loading
# --------------------------------------------------------------------------- #


class JsonNumber(str):
    """A bare JSON number literal, kept as its source text.

    Decimal fields must be JSON *strings*; a bare number is reported as
    malformed (``got JsonNumber``) instead of being silently accepted, because
    any other tool reading the same file would parse it as a float.
    """


def loads_json(text: str) -> Any:
    """``json.loads`` that never creates a float: every bare JSON number becomes
    a ``JsonNumber`` (a ``str`` subclass carrying the literal text)."""
    return json.loads(text, parse_float=JsonNumber, parse_int=JsonNumber)


def parse_timestamp(value: Any) -> datetime | Any:
    """Parse an ISO-8601 string to an aware UTC datetime.

    Returns the raw value unchanged if it cannot be parsed, so the validator
    reports it rather than the loader crashing. Naive datetimes stay naive.
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip())
        except ValueError:
            return value
    else:
        return value
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt
    return dt.astimezone(timezone.utc)


def parse_decimal_field(value: Any) -> Any:
    """JSON Decimal fields must be strings. Anything else is passed through raw
    (and later reported as malformed)."""
    if type(value) is str:  # JsonNumber deliberately excluded
        try:
            return Decimal(value.strip())
        except InvalidOperation:
            return value
    return value


_ORDER_KEYS = {
    "id", "venue", "symbol", "side", "order_type", "quantity", "notional", "limit_price",
    "leverage", "reduce_only", "time_in_force", "strategy_id", "proposed_at", "metadata",
}


def order_from_dict(d: dict[str, Any]) -> Order:
    """Build an Order from a JSON-shaped dict. Never raises on bad values: they
    are carried raw into the Order so ``validate_order`` reports them."""
    if not isinstance(d, dict):
        return Order(id="", venue="", symbol="", side="", order_type="", quantity=None,  # type: ignore[arg-type]
                     notional=None, limit_price=None, metadata={"_raw": repr(d)})  # type: ignore[arg-type]
    unknown = sorted(set(d) - _ORDER_KEYS)
    metadata = d.get("metadata", {})
    if unknown:
        metadata = dict(metadata) if isinstance(metadata, dict) else {"_raw_metadata": metadata}
        metadata["_unknown_keys"] = unknown
    lp = d.get("limit_price")
    return Order(
        id=d.get("id", ""),
        venue=d.get("venue", ""),
        symbol=d.get("symbol", ""),
        side=d.get("side", ""),
        order_type=d.get("order_type", ""),
        quantity=parse_decimal_field(d.get("quantity")),
        notional=parse_decimal_field(d.get("notional")),
        limit_price=None if lp is None else parse_decimal_field(lp),
        leverage=parse_decimal_field(d["leverage"]) if "leverage" in d else Decimal("1"),
        reduce_only=d.get("reduce_only", False),
        time_in_force=d.get("time_in_force", "gtc"),
        strategy_id=d.get("strategy_id", ""),
        proposed_at=parse_timestamp(d.get("proposed_at")),
        metadata=metadata,
    )


def orders_from_json(text: str) -> list[Order]:
    """Accept either a JSON list of orders or ``{"orders": [...]}``."""
    data = loads_json(text)
    if isinstance(data, dict) and "orders" in data:
        data = data["orders"]
    if not isinstance(data, list):
        raise ValueError("orders file must be a JSON list or an object with an 'orders' list")
    return [order_from_dict(d) for d in data]
