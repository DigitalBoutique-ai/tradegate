"""Canonical serialization and SHA-256 fingerprint of an order's economically
material fields. See SPEC.md §1.1.

Material fields, in this fixed order: venue, symbol, side, order_type, quantity,
notional, limit_price, leverage, reduce_only, time_in_force. Not id, proposed_at,
metadata or strategy_id.
"""

from __future__ import annotations

import hashlib
from decimal import Context, Decimal, Inexact, InvalidOperation
from typing import Any

FINGERPRINT_VERSION = "tradegate-fp-v1"
SCALE = 18
_QUANTUM = Decimal(1).scaleb(-SCALE)  # 1E-18
_CTX = Context(prec=80, traps=[Inexact, InvalidOperation])

MATERIAL_FIELDS = (
    "venue",
    "symbol",
    "side",
    "order_type",
    "quantity",
    "notional",
    "limit_price",
    "leverage",
    "reduce_only",
    "time_in_force",
)


class FingerprintError(ValueError):
    """The order cannot be canonicalized (non-Decimal numeric, too many decimal
    places, non-finite value, wrong type)."""


def canonical_decimal(value: Any, name: str = "value") -> str:
    """Plain-notation string at exactly 18 decimal places. Never rounds."""
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise FingerprintError(f"{name}: must be Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise FingerprintError(f"{name}: must be finite")
    try:
        q = value.quantize(_QUANTUM, context=_CTX)
    except Inexact:
        raise FingerprintError(f"{name}: more than {SCALE} decimal places") from None
    except InvalidOperation:  # pragma: no cover - prec=80 makes this unreachable for sane magnitudes
        raise FingerprintError(f"{name}: out of range") from None
    if q.is_zero():
        q = Decimal(0).quantize(_QUANTUM)  # collapse -0
    return format(q, "f")


def _canonical_str(value: Any, name: str, transform) -> str:
    if not isinstance(value, str):
        raise FingerprintError(f"{name}: must be str, got {type(value).__name__}")
    return transform(value.strip())


def canonical_fields(order: Any) -> list[tuple[str, str]]:
    """The (field, canonical value) pairs in fingerprint order."""
    reduce_only = getattr(order, "reduce_only")
    if not isinstance(reduce_only, bool):
        raise FingerprintError(f"reduce_only: must be bool, got {type(reduce_only).__name__}")
    limit_price = getattr(order, "limit_price")
    return [
        ("venue", _canonical_str(order.venue, "venue", str.lower)),
        ("symbol", _canonical_str(order.symbol, "symbol", str.upper)),
        ("side", _canonical_str(order.side, "side", str)),
        ("order_type", _canonical_str(order.order_type, "order_type", str)),
        ("quantity", canonical_decimal(order.quantity, "quantity")),
        ("notional", canonical_decimal(order.notional, "notional")),
        ("limit_price", "null" if limit_price is None else canonical_decimal(limit_price, "limit_price")),
        ("leverage", canonical_decimal(order.leverage, "leverage")),
        ("reduce_only", "true" if reduce_only else "false"),
        ("time_in_force", _canonical_str(order.time_in_force, "time_in_force", str)),
    ]


def canonical_serialization(order: Any) -> str:
    lines = [FINGERPRINT_VERSION]
    for name, value in canonical_fields(order):
        lines.append(f"{name}:{len(value)}:{value}")
    return "\n".join(lines) + "\n"


def fingerprint(order: Any) -> str:
    """SHA-256 hex digest of the canonical serialization."""
    return hashlib.sha256(canonical_serialization(order).encode("utf-8")).hexdigest()


def try_fingerprint(order: Any) -> str | None:
    try:
        return fingerprint(order)
    except (FingerprintError, AttributeError):
        return None
