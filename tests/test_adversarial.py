"""Acceptance gate 4: the adversarial suite, one named test per attack.

Each test plays the attacker (or the bug) and asserts the gate holds.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from tradegate.adapters.dryrun import DryRunAdapter, PlacementRefused
from tradegate.core.authz import authorize_interactive, authorize_under_mandate, parse_approval
from tradegate.core.fingerprint import canonical_serialization, fingerprint
from tradegate.core.limits import LimitsError, loads_limits, parse_limits
from tradegate.core.mandate import issue_mandate, load_mandate, revoke_mandate
from tradegate.core.orders import order_from_dict
from tradegate.core.rules import evaluate
from tradegate.core.tickets import EmissionRefused, emit_ticket
from tests.helpers import T0, check_one, make_context, make_limits, make_order, mandate_spec

LIMITS = parse_limits(make_limits())


def _authorized(gate):
    order, verdict, _ = check_one(gate)
    d = authorize_interactive(order, verdict, "yes", ["BTC-PERP"], gate.store)
    assert d.ok
    return order, verdict, d.authorization


# 1. Fingerprint collisions ----------------------------------------------------- #

def test_collision_attempt_field_reordering_in_json():
    d = make_order().to_dict()
    reordered = dict(reversed(list(d.items())))
    assert fingerprint(order_from_dict(d)) == fingerprint(order_from_dict(reordered))


def test_collision_attempt_value_smuggling_across_field_boundary():
    # venue "a\nsymbol:1:B" must not serialize like venue "a" + symbol "B": length prefixes prevent it.
    a = make_order(venue="hyperliquid", symbol="BTC-PERP")
    b = make_order(venue="hyperliquid\nsymbol:8:BTC-PERP", symbol="X")
    assert canonical_serialization(a) != canonical_serialization(b)
    assert fingerprint(a) != fingerprint(b)


def test_collision_attempt_swapping_quantity_and_notional():
    a = make_order(quantity=D("600"), notional=D("0.01"))
    b = make_order(quantity=D("0.01"), notional=D("600"))
    assert fingerprint(a) != fingerprint(b)


@pytest.mark.parametrize("x,y", [("0.01", "0.010"), ("0.01", "1E-2"), ("0.01", "10E-3"), ("0.01", "0.0100000")])
def test_decimal_representations_collapse_to_one_fingerprint(x, y):
    assert fingerprint(make_order(quantity=D(x))) == fingerprint(make_order(quantity=D(y)))


def test_decimal_beyond_precision_cannot_collide_by_rounding():
    a = make_order(quantity=D("0.010000000000000000"))
    b = make_order(quantity=D("0.0100000000000000001"))
    assert evaluate([b], make_context(), make_limits(), now=T0)[0].rule_id == "malformed"
    assert fingerprint(a) == fingerprint(make_order())


# 2. Mutated order with a stale valid verdict ---------------------------------- #

@pytest.mark.parametrize("change", [
    {"quantity": D("0.02"), "notional": D("1200")},
    {"side": "sell"},
    {"symbol": "ETH-PERP"},
    {"limit_price": D("61000"), "notional": D("610")},
    {"time_in_force": "ioc"},
    {"leverage": D("3")},
], ids=["size", "side", "symbol", "price", "tif", "leverage"])
def test_mutated_order_with_stale_valid_verdict_refused(gate, store, change):
    order, verdict, auth = _authorized(gate)
    with pytest.raises(EmissionRefused, match="verdict fingerprint does not match"):
        emit_ticket(replace(order, **change), verdict, auth, store=store, limits=LIMITS)
    assert store.tickets() == {}


# 3. Expired mandate ------------------------------------------------------------ #

def test_expired_mandate(gate, store, clock):
    issue_mandate(mandate_spec(expires_at=(T0 + timedelta(minutes=5)).isoformat()), store)
    clock.advance(300)
    order, verdict, _ = check_one(gate)
    ok, reason = authorize_under_mandate(order, "m1", store, verdict=verdict)
    assert not ok and "expired" in reason
    assert load_mandate(store, "m1").budget_remaining == D("2000")


# 4. Revoked mandate used mid-flight ------------------------------------------- #

def test_revoked_mandate_mid_flight(gate, store):
    issue_mandate(mandate_spec(), store)
    order, verdict, _ = check_one(gate)
    d = authorize_under_mandate(order, "m1", store, verdict=verdict)
    assert d.ok
    revoke_mandate(store, "m1", "revoked between authorize and emit")
    with pytest.raises(EmissionRefused, match="revoked"):
        emit_ticket(order, verdict, d.authorization, store=store, limits=LIMITS)


# 5. Budget exhaustion by one cent ---------------------------------------------- #

def test_budget_exhaustion_by_one_cent(gate, store):
    issue_mandate(mandate_spec(budget_notional="600.00", max_order_notional="600.00"), store)
    o1, v1, _ = check_one(gate, make_order(id="half", quantity=D("0.005"), notional=D("300")))
    assert authorize_under_mandate(o1, "m1", store, verdict=v1).ok
    o2, v2, _ = check_one(gate, make_order(id="over", quantity=D("0.0050002"), notional=D("300.01")))
    ok, reason = authorize_under_mandate(o2, "m1", store, verdict=v2)
    assert not ok and "exceeds mandate budget_remaining 300" in reason


# 6. Crash between budget write and ticket emit -------------------------------- #

def test_crash_between_budget_write_and_emit(gate, store):
    issue_mandate(mandate_spec(), store)
    store.fault_hook = lambda point: (_ for _ in ()).throw(SystemExit(f"crash {point}"))
    with pytest.raises(SystemExit, match="after_budget_write"):
        gate.check([make_order()], make_context(), make_limits(), mandate_id="m1")
    store.fault_hook = None
    assert load_mandate(store, "m1").budget_remaining == D("1400")  # budget lost
    assert store.tickets() == {}                                     # nothing emitted
    assert len(store.read("authorizations")) == 1                    # never duplicated


# 7. Replayed ticket ----------------------------------------------------------- #

def test_replayed_ticket(gate, store):
    order, verdict, auth = _authorized(gate)
    t = emit_ticket(order, verdict, auth, store=store, limits=LIMITS)
    adapter = DryRunAdapter(store)
    adapter.place(t)
    with pytest.raises(PlacementRefused, match="replay"):
        adapter.place(t)
    with pytest.raises(EmissionRefused, match="already produced ticket"):
        emit_ticket(order, verdict, auth, store=store, limits=LIMITS)


# 8. Engaged kill switch -------------------------------------------------------- #

def test_engaged_kill_switch_blocks_valid_pair(gate, store):
    order, verdict, auth = _authorized(gate)
    (store.dir / "HALT").touch()
    with pytest.raises(EmissionRefused, match="kill switch"):
        emit_ticket(order, verdict, auth, store=store, limits=LIMITS)


# 9. Empty limits file ---------------------------------------------------------- #

def test_empty_limits_file_blocks_every_order():
    with pytest.raises(LimitsError) as e:
        loads_limits("")
    vs = evaluate([make_order(id="a"), make_order(id="b", side="sell")], make_context(), e.value, now=T0)
    assert [v.rule_id for v in vs] == ["limits_unavailable", "limits_unavailable"]


def test_limits_with_one_key_typo_blocks():
    lim = make_limits()
    lim["max_order_notinal"] = lim.pop("max_order_notional")
    assert evaluate([make_order()], make_context(), lim, now=T0)[0].rule_id == "limits_unavailable"


# 10. Stale mark price --------------------------------------------------------- #

def test_stale_mark_price_blocks_market_order():
    ctx = make_context(marks={"hyperliquid:BTC-PERP": {"price": "60000", "at": (T0 - timedelta(seconds=31)).isoformat()}})
    (v,) = evaluate([make_order(order_type="market", limit_price=None)], ctx, make_limits(), now=T0)
    assert v.rule_id == "slippage_band" and "31s old" in v.message


# 11. Every parse_approval rejection branch ------------------------------------ #

@pytest.mark.parametrize("reply,branch", [
    ("", "empty reply"),
    ("ok", "must start with 'yes'"),
    ("\U0001F44D", "must start with 'yes'"),
    ("yes all", "batch word"),
    ("yes, but halve it", "after the yes"),
    ("yes if the price holds", "after the yes"),
    ("yes ETH", "from the batch"),
    ("yes DOGE", "not this order's symbol"),
    ("yes 0.1", "does not match this order"),
    ("yes 0,01", "ambiguous"),
])
def test_parse_approval_rejection_branch(reply, branch):
    accepted, reason = parse_approval(reply, make_order(), ["BTC-PERP", "ETH-PERP"])
    assert not accepted and branch in reason


# Extra: forged artefacts ------------------------------------------------------- #

def test_forged_pass_verdict_for_blocked_order(gate, store):
    order, verdict, _ = check_one(gate, make_order(quantity=D("0.1"), notional=D("6000")))
    assert verdict.verdict == "BLOCK"
    forged = replace(verdict, verdict="PASS", rule_id=None, message="PASS")
    ok, reason = authorize_interactive(order, forged, "yes", ["BTC-PERP"], store)
    assert not ok and "not recorded" in reason


def test_audit_hand_edit_detected(gate, store):
    check_one(gate)
    log = store.dir / "audit.jsonl"
    lines = log.read_text().splitlines()
    rec = json.loads(lines[0])
    rec["data"]["order"]["quantity"] = "10"
    lines[0] = json.dumps(rec)
    log.write_text("\n".join(lines) + "\n")
    res = store.audit.verify()
    assert not res.ok and res.break_line == 1
