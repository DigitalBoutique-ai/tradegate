"""Phase 2: limits.json loads strictly and fails closed."""

from __future__ import annotations

import json
from decimal import Decimal as D

import pytest

from tradegate.core.limits import LimitsError, load_limits, loads_limits, parse_limits
from tradegate.core.rules import evaluate
from tests.helpers import T0, make_context, make_limits, make_order


def test_valid_limits_parse():
    lim = parse_limits(make_limits(ticket_ttl_s={"default": 60, "per_venue": {"Binance": 15}}))
    assert lim.max_order_notional == D("5000")
    assert lim.venues == frozenset({"hyperliquid", "binance"})
    assert lim.ticket_ttl_s("binance") == 15 and lim.ticket_ttl_s("hyperliquid") == 60


def test_loads_limits_from_json_text():
    lim = loads_limits(json.dumps(make_limits()))
    assert lim.max_mark_age_s == 30 and lim.daily_order_count_global == 100


@pytest.mark.parametrize("text", ["", "   \n", "{}", "{not json", "null", "[]"],
                         ids=["empty", "whitespace", "empty-object", "garbage", "null", "list"])
def test_bad_limits_text_raises(text):
    with pytest.raises(LimitsError):
        loads_limits(text)


def test_empty_limits_file_blocks_rather_than_passes(tmp_path):
    p = tmp_path / "limits.json"
    p.write_text("")
    with pytest.raises(LimitsError, match="empty") as e:
        load_limits(p)
    (v,) = evaluate([make_order()], make_context(), e.value, now=T0)
    assert v.verdict == "BLOCK" and v.rule_id == "limits_unavailable"
    assert v.message == "BLOCK limits_unavailable: limits file is empty"


def test_missing_limits_file(tmp_path):
    with pytest.raises(LimitsError, match="not found"):
        load_limits(tmp_path / "nope.json")


def test_unreadable_limits_path(tmp_path):
    with pytest.raises(LimitsError, match="unreadable"):
        load_limits(tmp_path)  # a directory


def test_load_limits_from_file(tmp_path):
    p = tmp_path / "limits.json"
    p.write_text(json.dumps(make_limits()))
    assert load_limits(p).verdict_ttl_s == 120


@pytest.mark.parametrize(
    "override,match",
    [
        ({"version": 2}, "version must be 1"),
        ({"bogus_key": 1}, "unknown key"),
        ({"venues": []}, "venues must not be empty"),
        ({"venues": ["ok", ""]}, "list of non-empty strings"),
        ({"denylist": {"venues": []}}, "denylist missing required key"),
        ({"max_order_notional": 5000}, "must be a decimal string, got int"),
        ({"max_order_notional": "abc"}, "not a valid decimal"),
        ({"max_order_notional": "-1"}, "must be > 0"),
        ({"max_position_pct": "150"}, "percent in \\(0, 100\\]"),
        ({"leverage_enabled": "false"}, "leverage_enabled must be a boolean"),
        ({"max_mark_age_s": "30"}, "positive integer"),
        ({"max_mark_age_s": 0}, "must be > 0"),
        ({"max_mark_age_s": True}, "positive integer"),
        ({"daily_order_count": {"per_strategy": 5}}, "missing required key"),
        ({"ticket_ttl_s": {"default": 60, "per_venue": []}}, "per_venue must be an object"),
        ({"ticket_ttl_s": {"default": 60, "per_venue": {"kraken": 5}}}, "not in limits.venues"),
        ({"min_order_notional": "6000"}, "min_order_notional must be < max_order_notional"),
        ({"max_account_leverage": "0.5"}, "must be >= 1"),
    ],
    ids=lambda v: v if isinstance(v, str) else None,
)
def test_invalid_limits(override, match):
    with pytest.raises(LimitsError, match=match):
        parse_limits(make_limits(**override))


def test_json_float_in_limits_rejected():
    text = json.dumps(make_limits()).replace('"max_order_notional": "5000"', '"max_order_notional": 5000.0')
    with pytest.raises(LimitsError, match="got JsonNumber"):
        loads_limits(text)


def test_json_non_integer_number_for_int_field():
    text = json.dumps(make_limits()).replace('"max_mark_age_s": 30', '"max_mark_age_s": 30.5')
    with pytest.raises(LimitsError, match="positive integer"):
        loads_limits(text)


def test_limits_not_object():
    with pytest.raises(LimitsError, match="must be an object"):
        parse_limits([1])
