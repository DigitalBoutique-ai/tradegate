"""Mandates: pre-authorizations with hard edges, issued by a human, consumed by
the machine. See SPEC.md §5.

A mandate only substitutes for the human "yes". It never widens a Phase 2
rule: ``authorize_under_mandate`` (in ``authz.py``) requires a recorded PASS.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from .fingerprint import FingerprintError, canonical_decimal
from .orders import SIDES, parse_timestamp

MAX_LIFETIME = timedelta(days=7)


class MandateError(ValueError):
    """The mandate spec is invalid, or the mandate cannot be changed."""


@dataclass(frozen=True)
class Mandate:
    mandate_id: str
    issued_at: datetime
    expires_at: datetime
    venues: tuple[str, ...]
    symbols: tuple[str, ...]
    sides: tuple[str, ...]
    max_order_notional: Decimal
    budget_notional: Decimal
    budget_remaining: Decimal
    max_leverage: Decimal
    reduce_only_only: bool
    strategy_ids: tuple[str, ...]
    revoked_at: datetime | None = None

    def status(self, now: datetime) -> str:
        if self.revoked_at is not None:
            return "revoked"
        if now >= self.expires_at:
            return "expired"
        if self.budget_remaining <= 0:
            return "exhausted"
        return "active"

    def to_dict(self) -> dict[str, Any]:
        return {
            "mandate_id": self.mandate_id,
            "issued_at": self.issued_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "venues": list(self.venues),
            "symbols": list(self.symbols),
            "sides": list(self.sides),
            "max_order_notional": str(self.max_order_notional),
            "budget_notional": str(self.budget_notional),
            "budget_remaining": str(self.budget_remaining),
            "max_leverage": str(self.max_leverage),
            "reduce_only_only": self.reduce_only_only,
            "strategy_ids": list(self.strategy_ids),
            "revoked_at": self.revoked_at.isoformat() if self.revoked_at else None,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Mandate":
        return cls(
            mandate_id=d["mandate_id"],
            issued_at=parse_timestamp(d["issued_at"]),
            expires_at=parse_timestamp(d["expires_at"]),
            venues=tuple(d["venues"]),
            symbols=tuple(d["symbols"]),
            sides=tuple(d["sides"]),
            max_order_notional=Decimal(d["max_order_notional"]),
            budget_notional=Decimal(d["budget_notional"]),
            budget_remaining=Decimal(d["budget_remaining"]),
            max_leverage=Decimal(d["max_leverage"]),
            reduce_only_only=d["reduce_only_only"],
            strategy_ids=tuple(d["strategy_ids"]),
            revoked_at=parse_timestamp(d["revoked_at"]) if d.get("revoked_at") else None,
        )

    def consume(self, amount: Decimal) -> "Mandate":
        return replace(self, budget_remaining=self.budget_remaining - amount)


_SPEC_KEYS = {"expires_at", "venues", "symbols", "sides", "max_order_notional", "budget_notional",
              "max_leverage", "reduce_only_only", "strategy_ids", "mandate_id"}


def _names(spec: dict, key: str, transform) -> tuple[str, ...]:
    v = spec.get(key)
    if not isinstance(v, list) or not v:
        raise MandateError(f"mandate.{key} must be a non-empty list (no wildcards)")
    out = []
    for x in v:
        if type(x) is not str or not x.strip():
            raise MandateError(f"mandate.{key} entries must be non-empty strings")
        if x.strip() == "*":
            raise MandateError(f"mandate.{key} must not contain the wildcard '*'")
        out.append(transform(x.strip()))
    return tuple(out)


def _dec(spec: dict, key: str) -> Decimal:
    v = spec.get(key)
    if type(v) is not str:
        raise MandateError(f"mandate.{key} must be a decimal string, got {type(v).__name__}")
    try:
        d = Decimal(v.strip())
        canonical_decimal(d, key)
    except (InvalidOperation, FingerprintError):
        raise MandateError(f"mandate.{key} is not a valid decimal: {v!r}") from None
    return d


def parse_mandate_spec(spec: Any, *, now: datetime) -> Mandate:
    """Validate a human-written mandate spec. ``issued_at`` is always ``now``;
    ``budget_remaining`` always starts at ``budget_notional``."""
    if not isinstance(spec, dict):
        raise MandateError("mandate spec must be an object")
    unknown = sorted(set(spec) - _SPEC_KEYS)
    if unknown:
        raise MandateError(f"mandate spec has unknown key(s): {', '.join(unknown)} "
                           "(issued_at, budget_remaining and revoked_at are set by tradegate)")
    if "expires_at" not in spec or spec["expires_at"] in (None, ""):
        raise MandateError("mandate.expires_at is mandatory")
    expires = parse_timestamp(spec["expires_at"])
    if not isinstance(expires, datetime) or expires.tzinfo is None:
        raise MandateError("mandate.expires_at must be a timezone-aware ISO-8601 timestamp")
    if expires <= now:
        raise MandateError("mandate.expires_at must be in the future")
    if expires - now > MAX_LIFETIME:
        raise MandateError("mandate lifetime exceeds the 7-day maximum")

    venues = _names(spec, "venues", str.lower)
    symbols = _names(spec, "symbols", str.upper)
    sides = _names(spec, "sides", str)
    if any(s not in SIDES for s in sides):
        raise MandateError(f"mandate.sides must be drawn from {list(SIDES)}")
    strategy_ids = _names(spec, "strategy_ids", str)

    budget = _dec(spec, "budget_notional")
    max_order = _dec(spec, "max_order_notional")
    max_lev = _dec(spec, "max_leverage")
    if budget <= 0:
        raise MandateError("mandate.budget_notional must be > 0")
    if max_order <= 0 or max_order > budget:
        raise MandateError("mandate.max_order_notional must be > 0 and <= budget_notional")
    if max_lev < 1:
        raise MandateError("mandate.max_leverage must be >= 1")
    ro = spec.get("reduce_only_only", False)
    if not isinstance(ro, bool):
        raise MandateError("mandate.reduce_only_only must be a boolean")

    mid = spec.get("mandate_id") or f"mdt_{uuid.uuid4().hex[:16]}"
    if type(mid) is not str:
        raise MandateError("mandate.mandate_id must be a string")
    return Mandate(
        mandate_id=mid,
        issued_at=now,
        expires_at=expires,
        venues=venues,
        symbols=symbols,
        sides=sides,
        max_order_notional=max_order,
        budget_notional=budget,
        budget_remaining=budget,
        max_leverage=max_lev,
        reduce_only_only=ro,
        strategy_ids=strategy_ids,
    )


def issue_mandate(spec: Any, store: Any, *, now: datetime | None = None) -> Mandate:
    now = now or store.clock()
    mandate = parse_mandate_spec(spec, now=now)
    with store.lock():
        if store.get("mandates", mandate.mandate_id) is not None:
            raise MandateError(f"mandate '{mandate.mandate_id}' already exists")
        store.put("mandates", mandate.mandate_id, mandate.to_dict())
        store.audit.append("mandate_issued", fingerprint=None, data=mandate.to_dict(), now=now)
    return mandate


def load_mandate(store: Any, mandate_id: str) -> Mandate | None:
    d = store.get("mandates", mandate_id)
    return Mandate.from_dict(d) if d else None


def revoke_mandate(store: Any, mandate_id: str, reason: str, *, now: datetime | None = None) -> Mandate:
    if not isinstance(reason, str) or not reason.strip():
        raise MandateError("revoke requires a non-empty --reason")
    now = now or store.clock()
    with store.lock():
        m = load_mandate(store, mandate_id)
        if m is None:
            raise MandateError(f"mandate '{mandate_id}' not found")
        if m.revoked_at is not None:
            raise MandateError(f"mandate '{mandate_id}' already revoked at {m.revoked_at.isoformat()}")
        m = replace(m, revoked_at=now)
        store.put("mandates", mandate_id, m.to_dict())
        store.audit.append("mandate_revoked", fingerprint=None,
                           data={"mandate_id": mandate_id, "reason": reason.strip(),
                                 "budget_remaining": m.budget_remaining}, now=now)
    return m
