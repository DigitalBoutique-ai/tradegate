"""Phase 1: Order validation and JSON loading."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal as D

import pytest

from tradegate.core.orders import (
    loads_json,
    order_from_dict,
    orders_from_json,
    parse_timestamp,
    validate_order,
)
from tests.helpers import make_order, mutate

VENUES = frozenset({"hyperliquid", "binance"})


def test_valid_order_has_no_problems():
    assert validate_order(make_order(), VENUES) == []


@pytest.mark.parametrize(
    "change,expected",
    [
        ({"id": ""}, "id: must be a non-empty string"),
        ({"venue": " "}, "venue: must be a non-empty string"),
        ({"venue": "kraken"}, "venue: unknown venue 'kraken'"),
        ({"symbol": ""}, "symbol: must be a non-empty string"),
        ({"side": "BUY"}, "side: must be one of"),
        ({"order_type": "stop"}, "order_type: must be one of"),
        ({"quantity": D("-1")}, "quantity: must be > 0"),
        ({"quantity": D("0")}, "quantity: must be > 0"),
        ({"quantity": 0.01}, "quantity: must be Decimal, got float"),
        ({"notional": "600"}, "notional: must be Decimal, got str"),
        ({"notional": D("NaN")}, "notional: must be finite"),
        ({"quantity": D("1.0000000000000000001")}, "quantity: more than 18 decimal places"),
        ({"limit_price": None}, "limit_price: limit order requires limit_price"),
        ({"limit_price": D("-5")}, "limit_price: must be > 0"),
        ({"order_type": "market"}, "limit_price: market order must not have limit_price"),
        ({"leverage": D("0.5")}, "leverage: must be >= 1"),
        ({"leverage": 2}, "leverage: must be Decimal, got int"),
        ({"reduce_only": "yes"}, "reduce_only: must be bool, got str"),
        ({"time_in_force": "day"}, "time_in_force: must be one of"),
        ({"strategy_id": ""}, "strategy_id: must be a non-empty string"),
        ({"proposed_at": "2026-12-08"}, "proposed_at: must be a datetime"),
        ({"proposed_at": datetime(2026, 12, 8, 12)}, "proposed_at: must be timezone-aware"),
        ({"metadata": []}, "metadata: must be a dict"),
    ],
    ids=lambda v: v if isinstance(v, str) else None,
)
def test_validation_problem(change, expected):
    problems = validate_order(mutate(make_order(), **change), VENUES)
    assert any(p.startswith(expected) for p in problems), problems


def test_validate_rejects_non_order():
    assert validate_order({"id": "x"}) == ["order: must be Order, got dict"]


def test_venue_check_skipped_without_known_venues():
    assert validate_order(make_order(venue="kraken"), None) == []


def test_loads_json_never_creates_float():
    data = loads_json('{"a": 1.5, "b": [2], "c": "1.5"}')
    assert type(data["a"]).__name__ == "JsonNumber" and data["a"] == "1.5"
    assert type(data["b"][0]).__name__ == "JsonNumber"
    assert type(data["c"]) is str
    assert not any(isinstance(v, float) for v in (data["a"], data["b"][0]))


def test_order_from_dict_round_trip():
    o = make_order()
    back = order_from_dict(loads_json(__import__("json").dumps(o.to_dict())))
    assert back == o
    assert validate_order(back, VENUES) == []


def test_order_from_dict_json_number_is_malformed():
    d = make_order().to_dict()
    d["quantity"] = D("0.01")  # library callers may pass Decimal directly
    d["notional"] = 600
    problems = validate_order(order_from_dict(d), VENUES)
    assert "quantity: must be Decimal" not in " ".join(problems)
    assert any(p.startswith("notional: must be Decimal, got int") for p in problems)


def test_order_from_dict_bare_json_float_is_malformed_via_loader():
    text = '[{"id":"o1","venue":"hyperliquid","symbol":"BTC-PERP","side":"buy","order_type":"market",' \
           '"quantity":0.01,"notional":"600","strategy_id":"s","proposed_at":"2026-12-08T12:00:00Z"}]'
    (o,) = orders_from_json(text)
    problems = validate_order(o, VENUES)
    assert any(p.startswith("quantity: must be Decimal, got JsonNumber") for p in problems), problems


def test_order_from_dict_unparseable_decimal_string_carried_raw():
    d = make_order().to_dict()
    d["quantity"] = "abc"
    o = order_from_dict(d)
    assert o.quantity == "abc"
    assert any(p.startswith("quantity: must be Decimal, got str") for p in validate_order(o, VENUES))


def test_order_from_dict_unknown_keys_recorded_in_metadata():
    d = make_order().to_dict()
    d["price"] = "1"
    assert order_from_dict(d).metadata["_unknown_keys"] == ["price"]


def test_order_from_dict_non_dict():
    o = order_from_dict(["nope"])
    assert validate_order(o, VENUES)


def test_orders_from_json_accepts_wrapper_and_list():
    one = __import__("json").dumps(make_order().to_dict())
    assert len(orders_from_json(f"[{one}]")) == 1
    assert len(orders_from_json(f'{{"orders": [{one}]}}')) == 1
    with pytest.raises(ValueError):
        orders_from_json('{"x": 1}')


def test_parse_timestamp():
    assert parse_timestamp("2026-12-08T12:00:00Z").tzinfo is not None
    assert parse_timestamp("2026-12-08T14:00:00+02:00").hour == 12
    assert parse_timestamp("garbage") == "garbage"
    assert parse_timestamp(5) == 5
    assert parse_timestamp("2026-12-08T12:00:00").tzinfo is None
