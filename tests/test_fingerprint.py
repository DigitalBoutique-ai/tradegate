"""Phase 1: canonicalization and fingerprint binding.

Table-driven: one parametrized case per field so a failure names the field.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

import pytest

from tradegate.core.fingerprint import (
    FINGERPRINT_VERSION,
    MATERIAL_FIELDS,
    FingerprintError,
    canonical_decimal,
    canonical_serialization,
    fingerprint,
    try_fingerprint,
)
from tests.helpers import T0, make_order, mutate

BASE = make_order()
BASE_FP = fingerprint(BASE)


# --- every material field changes the fingerprint ------------------------- #

MATERIAL_MUTATIONS = [
    pytest.param("venue", {"venue": "binance"}, id="venue"),
    pytest.param("symbol", {"symbol": "ETH-PERP"}, id="symbol"),
    pytest.param("side", {"side": "sell"}, id="side"),
    pytest.param("order_type", {"order_type": "market", "limit_price": None}, id="order_type"),
    pytest.param("quantity", {"quantity": D("0.011")}, id="quantity"),
    pytest.param("notional", {"notional": D("600.01")}, id="notional"),
    pytest.param("limit_price", {"limit_price": D("60000.5")}, id="limit_price"),
    pytest.param("leverage", {"leverage": D("2")}, id="leverage"),
    pytest.param("reduce_only", {"reduce_only": True}, id="reduce_only"),
    pytest.param("time_in_force", {"time_in_force": "ioc"}, id="time_in_force"),
]


@pytest.mark.parametrize("field,change", MATERIAL_MUTATIONS)
def test_material_field_mutation_changes_fingerprint(field, change):
    assert fingerprint(mutate(BASE, **change)) != BASE_FP, f"{field} is not bound by the fingerprint"


def test_every_material_field_has_a_mutation_case():
    assert {p.values[0] for p in MATERIAL_MUTATIONS} == set(MATERIAL_FIELDS)


# --- non-material fields do not ------------------------------------------- #

NON_MATERIAL_MUTATIONS = [
    pytest.param("id", {"id": "o-other"}, id="id"),
    pytest.param("proposed_at", {"proposed_at": T0 + timedelta(hours=3)}, id="proposed_at"),
    pytest.param("metadata", {"metadata": {"note": "anything"}}, id="metadata"),
    pytest.param("strategy_id", {"strategy_id": "strat-b"}, id="strategy_id"),
]


@pytest.mark.parametrize("field,change", NON_MATERIAL_MUTATIONS)
def test_non_material_field_mutation_keeps_fingerprint(field, change):
    assert fingerprint(mutate(BASE, **change)) == BASE_FP, f"{field} should not affect the fingerprint"


# --- canonicalization equivalences ----------------------------------------- #

EQUIVALENT = [
    pytest.param({"quantity": D("0.010")}, id="quantity-trailing-zero"),
    pytest.param({"quantity": D("1E-2")}, id="quantity-exponent-form"),
    pytest.param({"notional": D("600.00")}, id="notional-trailing-zeros"),
    pytest.param({"notional": D("6E+2")}, id="notional-positive-exponent"),
    pytest.param({"limit_price": D("60000.000000000000000000")}, id="limit-price-18dp-zeros"),
    pytest.param({"leverage": D("1.0")}, id="leverage-1.0"),
    pytest.param({"venue": "  Hyperliquid \t"}, id="venue-whitespace-and-case"),
    pytest.param({"symbol": " btc-perp\n"}, id="symbol-whitespace-and-case"),
]


@pytest.mark.parametrize("change", EQUIVALENT)
def test_representation_only_changes_keep_fingerprint(change):
    assert fingerprint(mutate(BASE, **change)) == BASE_FP


def test_canonical_decimal_fixed_exponent():
    assert canonical_decimal(D("1.5")) == "1.500000000000000000"
    assert canonical_decimal(D("1.50")) == "1.500000000000000000"
    assert canonical_decimal(D("1E+3")) == "1000.000000000000000000"


def test_canonical_decimal_negative_zero_collapses():
    assert canonical_decimal(D("-0")) == canonical_decimal(D("0")) == "0.000000000000000000"


def test_canonical_decimal_accepts_exactly_18_places():
    assert canonical_decimal(D("0.000000000000000001")) == "0.000000000000000001"


def test_canonical_decimal_refuses_to_round_19_places():
    with pytest.raises(FingerprintError, match="more than 18 decimal places"):
        canonical_decimal(D("1.0000000000000000001"))


@pytest.mark.parametrize("bad", [D("NaN"), D("Infinity"), D("-Infinity")], ids=["nan", "inf", "-inf"])
def test_canonical_decimal_rejects_non_finite(bad):
    with pytest.raises(FingerprintError, match="finite"):
        canonical_decimal(bad)


@pytest.mark.parametrize("bad", [1.5, 1, "1.5", True, None], ids=["float", "int", "str", "bool", "none"])
def test_canonical_decimal_rejects_non_decimal(bad):
    with pytest.raises(FingerprintError, match="must be Decimal"):
        canonical_decimal(bad)


def test_float_in_order_fails_fingerprint():
    with pytest.raises(FingerprintError):
        fingerprint(mutate(BASE, quantity=0.01))  # type: ignore[arg-type]
    assert try_fingerprint(mutate(BASE, quantity=0.01)) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "change,match",
    [
        ({"venue": 7}, "venue: must be str"),
        ({"reduce_only": 1}, "reduce_only: must be bool"),
        ({"time_in_force": None}, "time_in_force: must be str"),
    ],
    ids=["venue-not-str", "reduce-only-not-bool", "tif-not-str"],
)
def test_wrong_types_fail_fingerprint(change, match):
    with pytest.raises(FingerprintError, match=match):
        fingerprint(mutate(BASE, **change))


def test_serialization_shape_is_fixed_and_length_prefixed():
    text = canonical_serialization(BASE)
    lines = text.rstrip("\n").split("\n")
    assert lines[0] == FINGERPRINT_VERSION
    assert [ln.split(":", 1)[0] for ln in lines[1:]] == list(MATERIAL_FIELDS)
    assert "symbol:8:BTC-PERP" in lines
    assert "limit_price:24:60000.000000000000000000" in lines
    assert lines[-1] == "time_in_force:3:gtc"
    assert text.endswith("\n")


def test_market_order_null_limit_price():
    m = make_order(order_type="market", limit_price=None)
    assert "limit_price:4:null" in canonical_serialization(m)


def test_fingerprint_is_sha256_hex():
    assert len(BASE_FP) == 64 and all(c in "0123456789abcdef" for c in BASE_FP)
