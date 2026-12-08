"""Phase 2: context parsing fails closed (context_unavailable)."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from tradegate.core.orders import loads_json
from tradegate.core.rules import ContextError, evaluate, parse_context
from tests.helpers import T0, make_context, make_limits, make_order

POS = {"venue": "hyperliquid", "symbol": "BTC-PERP", "quantity": "1", "mark_price": "60000"}


@pytest.mark.parametrize(
    "override,match",
    [
        ({"equity": 10000}, "must be a decimal string"),
        ({"equity": "abc"}, "not a valid decimal"),
        ({"free_collateral": "-1"}, "must be >= 0"),
        ({"positions": {}}, "positions must be a list"),
        ({"positions": [{"venue": "x"}]}, "needs venue, symbol, quantity, mark_price"),
        ({"positions": [{**POS, "venue": 3}]}, "venue/symbol must be strings"),
        ({"positions": [{**POS, "mark_price": "0"}]}, "mark_price must be > 0"),
        ({"marks": []}, "marks must be an object"),
        ({"marks": {"BTC-PERP": {"price": "1", "at": T0.isoformat()}}}, "must be 'venue:SYMBOL'"),
        ({"marks": {"hyperliquid:BTC-PERP": {"price": "1"}}}, "needs price and at"),
        ({"marks": {"hyperliquid:BTC-PERP": {"price": "1", "at": "2026-12-08T12:00:00"}}}, "timezone-aware"),
        ({"daily": []}, "daily must be an object"),
        ({"daily": {"date": "08/12/2026"}}, "YYYY-MM-DD"),
        ({"daily": {"order_counts": []}}, "order_counts must be an object"),
        ({"daily": {"order_counts": {"s": -1}}}, "non-negative integer"),
        ({"daily": {"global_count": True}}, "non-negative integer"),
        ({"recent": {}}, "recent must be a list"),
        ({"recent": [{"status": "placed"}]}, "needs a fingerprint string"),
        ({"recent": [{"fingerprint": "ab", "at": "yesterday"}]}, "timezone-aware"),
    ],
    ids=lambda v: v if isinstance(v, str) else None,
)
def test_invalid_context(override, match):
    with pytest.raises(ContextError, match=match):
        parse_context(make_context(**override))
    (v,) = evaluate([make_order()], make_context(**override), make_limits(), now=T0)
    assert v.rule_id == "context_unavailable"


def test_context_not_object():
    with pytest.raises(ContextError, match="must be an object"):
        parse_context([])


def test_parsed_context_passes_through():
    ctx = parse_context(make_context())
    assert parse_context(ctx) is ctx


def test_positions_on_same_key_are_summed_and_keys_normalised():
    ctx = parse_context(make_context(positions=[POS, {**POS, "venue": " HyperLiquid", "symbol": "btc-perp", "quantity": "-0.25"}]))
    assert ctx.positions == {"hyperliquid:BTC-PERP": D("0.75")}


def test_context_from_json_text_accepts_integer_counts():
    text = '{"equity": "100", "free_collateral": "100", "daily": {"order_counts": {"s": 3}, "global_count": 3}}'
    ctx = parse_context(loads_json(text))
    assert ctx.order_counts == {"s": 3} and ctx.global_count == 3


def test_context_json_float_rejected():
    with pytest.raises(ContextError, match="got JsonNumber"):
        parse_context(loads_json('{"equity": 100.5, "free_collateral": "1"}'))


def test_recent_default_status():
    ctx = parse_context(make_context(recent=[{"fingerprint": "ab", "at": T0.isoformat()}]))
    assert ctx.recent[0].status == "authorized"
