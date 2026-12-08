"""``limits.json`` loading and validation. Fail closed: any problem raises
``LimitsError`` and the rules engine turns that into a BLOCK of every order
with ``rule_id=limits_unavailable``. See SPEC.md §2.3."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .fingerprint import FingerprintError, canonical_decimal
from .orders import JsonNumber, loads_json


class LimitsError(ValueError):
    """Limits are missing, unparseable, incomplete or invalid."""


@dataclass(frozen=True)
class Limits:
    venues: frozenset[str]
    denylist_venues: frozenset[str]
    denylist_symbols: frozenset[str]
    max_order_notional: Decimal
    min_order_notional: Decimal
    max_position_pct: Decimal
    max_venue_exposure_pct: Decimal
    cash_buffer_pct: Decimal
    leverage_enabled: bool
    max_order_leverage: Decimal
    max_account_leverage: Decimal
    slippage_band_bps: Decimal
    max_mark_age_s: int
    limit_price_tolerance_bps: Decimal
    daily_order_count_per_strategy: int
    daily_order_count_global: int
    daily_realized_loss: Decimal
    dedupe_window_s: int
    verdict_ttl_s: int
    ticket_ttl_default_s: int
    ticket_ttl_per_venue: dict[str, int] = field(default_factory=dict, compare=False, hash=False)

    def ticket_ttl_s(self, venue: str) -> int:
        return self.ticket_ttl_per_venue.get(venue.strip().lower(), self.ticket_ttl_default_s)


_TOP_KEYS = {
    "version", "venues", "denylist", "max_order_notional", "min_order_notional", "max_position_pct",
    "max_venue_exposure_pct", "cash_buffer_pct", "leverage_enabled", "max_order_leverage",
    "max_account_leverage", "slippage_band_bps", "max_mark_age_s", "limit_price_tolerance_bps",
    "daily_order_count", "daily_realized_loss", "dedupe_window_s", "verdict_ttl_s", "ticket_ttl_s",
}


def _exact_keys(obj: Any, keys: set[str], where: str) -> dict:
    if not isinstance(obj, dict):
        raise LimitsError(f"{where} must be an object")
    missing = sorted(keys - set(obj))
    if missing:
        raise LimitsError(f"{where} missing required key(s): {', '.join(missing)}")
    unknown = sorted(set(obj) - keys)
    if unknown:
        raise LimitsError(f"{where} has unknown key(s): {', '.join(unknown)}")
    return obj


def _dec(obj: dict, key: str, *, where: str = "limits") -> Decimal:
    v = obj[key]
    if type(v) is not str:
        raise LimitsError(f"{where}.{key} must be a decimal string, got {type(v).__name__}")
    try:
        d = Decimal(v.strip())
        canonical_decimal(d, key)
    except (InvalidOperation, FingerprintError):
        raise LimitsError(f"{where}.{key} is not a valid decimal: {v!r}") from None
    if d <= 0:
        raise LimitsError(f"{where}.{key} must be > 0")
    return d


def _pct(obj: dict, key: str) -> Decimal:
    d = _dec(obj, key)
    if d > 100:
        raise LimitsError(f"limits.{key} must be a percent in (0, 100], got {d}")
    return d


def _int(obj: dict, key: str, *, where: str = "limits") -> int:
    v = obj[key]
    if isinstance(v, JsonNumber):
        if not v.isdigit():
            raise LimitsError(f"{where}.{key} must be a positive integer, got {v}")
        v = int(v)
    if isinstance(v, bool) or not isinstance(v, int):
        raise LimitsError(f"{where}.{key} must be a positive integer, got {type(v).__name__}")
    if v <= 0:
        raise LimitsError(f"{where}.{key} must be > 0")
    return v


def _str_list(v: Any, where: str, *, non_empty: bool) -> list[str]:
    if not isinstance(v, list) or not all(type(x) is str and x.strip() for x in v):
        raise LimitsError(f"{where} must be a list of non-empty strings")
    if non_empty and not v:
        raise LimitsError(f"{where} must not be empty")
    return v


def parse_limits(raw: Any) -> Limits:
    obj = _exact_keys(raw, _TOP_KEYS, "limits")
    v = obj["version"]
    if not ((isinstance(v, JsonNumber) and v == "1") or (type(v) is int and v == 1)):
        raise LimitsError(f"limits.version must be 1, got {v!r}")

    venues = frozenset(s.strip().lower() for s in _str_list(obj["venues"], "limits.venues", non_empty=True))
    deny = _exact_keys(obj["denylist"], {"venues", "symbols"}, "limits.denylist")
    deny_v = frozenset(s.strip().lower() for s in _str_list(deny["venues"], "limits.denylist.venues", non_empty=False))
    deny_s = frozenset(s.strip().upper() for s in _str_list(deny["symbols"], "limits.denylist.symbols", non_empty=False))

    if not isinstance(obj["leverage_enabled"], bool):
        raise LimitsError("limits.leverage_enabled must be a boolean")

    doc = _exact_keys(obj["daily_order_count"], {"per_strategy", "global"}, "limits.daily_order_count")
    ttl = _exact_keys(obj["ticket_ttl_s"], {"default", "per_venue"}, "limits.ticket_ttl_s")
    per_venue_raw = ttl["per_venue"]
    if not isinstance(per_venue_raw, dict):
        raise LimitsError("limits.ticket_ttl_s.per_venue must be an object")
    per_venue: dict[str, int] = {}
    for k in per_venue_raw:
        kv = k.strip().lower()
        if kv not in venues:
            raise LimitsError(f"limits.ticket_ttl_s.per_venue has venue '{kv}' not in limits.venues")
        per_venue[kv] = _int(per_venue_raw, k, where="limits.ticket_ttl_s.per_venue")

    limits = Limits(
        venues=venues,
        denylist_venues=deny_v,
        denylist_symbols=deny_s,
        max_order_notional=_dec(obj, "max_order_notional"),
        min_order_notional=_dec(obj, "min_order_notional"),
        max_position_pct=_pct(obj, "max_position_pct"),
        max_venue_exposure_pct=_pct(obj, "max_venue_exposure_pct"),
        cash_buffer_pct=_pct(obj, "cash_buffer_pct"),
        leverage_enabled=obj["leverage_enabled"],
        max_order_leverage=_dec(obj, "max_order_leverage"),
        max_account_leverage=_dec(obj, "max_account_leverage"),
        slippage_band_bps=_dec(obj, "slippage_band_bps"),
        max_mark_age_s=_int(obj, "max_mark_age_s"),
        limit_price_tolerance_bps=_dec(obj, "limit_price_tolerance_bps"),
        daily_order_count_per_strategy=_int(doc, "per_strategy", where="limits.daily_order_count"),
        daily_order_count_global=_int(doc, "global", where="limits.daily_order_count"),
        daily_realized_loss=_dec(obj, "daily_realized_loss"),
        dedupe_window_s=_int(obj, "dedupe_window_s"),
        verdict_ttl_s=_int(obj, "verdict_ttl_s"),
        ticket_ttl_default_s=_int(ttl, "default", where="limits.ticket_ttl_s"),
        ticket_ttl_per_venue=per_venue,
    )
    if limits.min_order_notional >= limits.max_order_notional:
        raise LimitsError("limits.min_order_notional must be < max_order_notional")
    if limits.max_order_leverage < 1 or limits.max_account_leverage < 1:
        raise LimitsError("limits.max_order_leverage and max_account_leverage must be >= 1")
    return limits


def loads_limits(text: str) -> Limits:
    if not text or not text.strip():
        raise LimitsError("limits file is empty")
    try:
        raw = loads_json(text)
    except ValueError as e:
        raise LimitsError(f"limits file is not valid JSON: {e}") from None
    return parse_limits(raw)


def load_limits(path: str | Path) -> Limits:
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise LimitsError(f"limits file not found: {p}") from None
    except OSError as e:
        raise LimitsError(f"limits file unreadable: {e}") from None
    return loads_limits(text)


def limits_to_dict(limits: Limits) -> dict:
    """JSON-shaped dict that ``parse_limits`` accepts (Decimals as strings)."""
    return {
        "version": 1,
        "venues": sorted(limits.venues),
        "denylist": {"venues": sorted(limits.denylist_venues), "symbols": sorted(limits.denylist_symbols)},
        "max_order_notional": str(limits.max_order_notional),
        "min_order_notional": str(limits.min_order_notional),
        "max_position_pct": str(limits.max_position_pct),
        "max_venue_exposure_pct": str(limits.max_venue_exposure_pct),
        "cash_buffer_pct": str(limits.cash_buffer_pct),
        "leverage_enabled": limits.leverage_enabled,
        "max_order_leverage": str(limits.max_order_leverage),
        "max_account_leverage": str(limits.max_account_leverage),
        "slippage_band_bps": str(limits.slippage_band_bps),
        "max_mark_age_s": limits.max_mark_age_s,
        "limit_price_tolerance_bps": str(limits.limit_price_tolerance_bps),
        "daily_order_count": {"per_strategy": limits.daily_order_count_per_strategy,
                              "global": limits.daily_order_count_global},
        "daily_realized_loss": str(limits.daily_realized_loss),
        "dedupe_window_s": limits.dedupe_window_s,
        "verdict_ttl_s": limits.verdict_ttl_s,
        "ticket_ttl_s": {"default": limits.ticket_ttl_default_s, "per_venue": dict(limits.ticket_ttl_per_venue)},
    }
