"""Shared test factories. Decimal everywhere; no float literals in order fields."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from tradegate.core.orders import Order

T0 = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)


def at(seconds: int = 0) -> datetime:
    return T0 + timedelta(seconds=seconds)


def make_order(**overrides) -> Order:
    base = dict(
        id="o1",
        venue="hyperliquid",
        symbol="BTC-PERP",
        side="buy",
        order_type="limit",
        quantity=D("0.01"),
        notional=D("600"),
        limit_price=D("60000"),
        leverage=D("1"),
        reduce_only=False,
        time_in_force="gtc",
        strategy_id="strat-a",
        proposed_at=T0,
        metadata={},
    )
    base.update(overrides)
    return Order(**base)


def mutate(order: Order, **changes) -> Order:
    return replace(order, **changes)


def make_limits(**overrides) -> dict:
    """A valid limits dict (JSON-shaped: Decimals as strings)."""
    base = {
        "version": 1,
        "venues": ["hyperliquid", "binance"],
        "denylist": {"venues": [], "symbols": []},
        "max_order_notional": "5000",
        "min_order_notional": "10",
        "max_position_pct": "25",
        "max_venue_exposure_pct": "60",
        "cash_buffer_pct": "20",
        "leverage_enabled": False,
        "max_order_leverage": "3",
        "max_account_leverage": "2",
        "slippage_band_bps": "50",
        "max_mark_age_s": 30,
        "limit_price_tolerance_bps": "1",
        "daily_order_count": {"per_strategy": 20, "global": 100},
        "daily_realized_loss": "500",
        "dedupe_window_s": 300,
        "verdict_ttl_s": 120,
        "ticket_ttl_s": {"default": 60, "per_venue": {}},
    }
    base.update(overrides)
    return base


def make_context(**overrides) -> dict:
    base = {
        "equity": "10000",
        "free_collateral": "10000",
        "positions": [],
        "marks": {
            "hyperliquid:BTC-PERP": {"price": "60000", "at": T0.isoformat()},
            "hyperliquid:ETH-PERP": {"price": "3000", "at": T0.isoformat()},
            "binance:SOLUSDT": {"price": "150", "at": T0.isoformat()},
        },
        "daily": {"date": "2026-12-08", "order_counts": {}, "global_count": 0, "realized_pnl": "0"},
        "recent": [],
    }
    base.update(overrides)
    return base


def mandate_spec(**overrides) -> dict:
    base = {
        "mandate_id": "m1",
        "expires_at": (T0 + timedelta(days=1)).isoformat(),
        "venues": ["hyperliquid"],
        "symbols": ["BTC-PERP", "ETH-PERP"],
        "sides": ["buy", "sell"],
        "max_order_notional": "1000",
        "budget_notional": "2000",
        "max_leverage": "1",
        "reduce_only_only": False,
        "strategy_ids": ["strat-a"],
    }
    base.update(overrides)
    return base


def check_one(gate, order=None, **kw):
    """Run a single order through Gate.check and return (order, verdict)."""
    order = order or make_order()
    res = gate.check([order], kw.pop("ctx", None) or make_context(), kw.pop("limits", None) or make_limits(), **kw)
    return order, res.verdicts[0], res
