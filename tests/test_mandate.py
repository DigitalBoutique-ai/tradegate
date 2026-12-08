"""Phase 3 Mode B: mandates."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

import pytest

from tradegate.core.authz import authorize_interactive, authorize_under_mandate
from tradegate.core.limits import parse_limits
from tradegate.core.mandate import Mandate, MandateError, issue_mandate, load_mandate, parse_mandate_spec, revoke_mandate
from tradegate.core.tickets import emit_ticket
from tests.helpers import T0, check_one, make_context, make_limits, make_order, mandate_spec

LIMITS = parse_limits(make_limits())


# --- issuing ----------------------------------------------------------------- #

def test_issue_sets_issued_at_and_budget(store):
    m = issue_mandate(mandate_spec(), store)
    assert m.issued_at == T0 and m.budget_remaining == D("2000")
    assert load_mandate(store, "m1") == m
    assert Mandate.from_dict(m.to_dict()) == m
    assert store.audit.records()[-1]["kind"] == "mandate_issued"


def test_issue_generates_id_when_absent(store):
    spec = mandate_spec()
    del spec["mandate_id"]
    assert issue_mandate(spec, store).mandate_id.startswith("mdt_")


@pytest.mark.parametrize(
    "override,match",
    [
        ({"expires_at": None}, "expires_at is mandatory"),
        ({"expires_at": "2026-12-09T12:00:00"}, "timezone-aware"),
        ({"expires_at": (T0 - timedelta(seconds=1)).isoformat()}, "in the future"),
        ({"expires_at": (T0 + timedelta(days=7, seconds=1)).isoformat()}, "7-day maximum"),
        ({"venues": []}, "non-empty list"),
        ({"symbols": ["*"]}, "wildcard"),
        ({"strategy_ids": [""]}, "non-empty strings"),
        ({"sides": ["long"]}, "sides must be drawn from"),
        ({"budget_notional": "0"}, "budget_notional must be > 0"),
        ({"budget_notional": 2000}, "decimal string"),
        ({"budget_notional": "lots"}, "not a valid decimal"),
        ({"max_order_notional": "2001"}, "max_order_notional must be > 0 and <= budget_notional"),
        ({"max_leverage": "0.5"}, "max_leverage must be >= 1"),
        ({"reduce_only_only": "no"}, "reduce_only_only must be a boolean"),
        ({"budget_remaining": "99999"}, "unknown key"),
        ({"issued_at": "2020-01-01T00:00:00Z"}, "unknown key"),
        ({"mandate_id": 5}, "mandate_id must be a string"),
    ],
    ids=lambda v: v if isinstance(v, str) else None,
)
def test_invalid_mandate_spec(override, match):
    with pytest.raises(MandateError, match=match):
        parse_mandate_spec(mandate_spec(**override), now=T0)


def test_expires_at_key_missing_entirely():
    spec = mandate_spec()
    del spec["expires_at"]
    with pytest.raises(MandateError, match="mandatory"):
        parse_mandate_spec(spec, now=T0)


def test_exactly_seven_days_allowed():
    m = parse_mandate_spec(mandate_spec(expires_at=(T0 + timedelta(days=7)).isoformat()), now=T0)
    assert m.expires_at - m.issued_at == timedelta(days=7)


def test_spec_must_be_object():
    with pytest.raises(MandateError):
        parse_mandate_spec([], now=T0)


def test_duplicate_mandate_id(store):
    issue_mandate(mandate_spec(), store)
    with pytest.raises(MandateError, match="already exists"):
        issue_mandate(mandate_spec(), store)


# --- revoking ---------------------------------------------------------------- #

def test_revoke(store, clock):
    issue_mandate(mandate_spec(), store)
    clock.advance(10)
    m = revoke_mandate(store, "m1", "strategy misbehaving")
    assert m.revoked_at == clock() and m.status(clock()) == "revoked"
    rec = store.audit.records()[-1]
    assert rec["kind"] == "mandate_revoked" and rec["data"]["reason"] == "strategy misbehaving"


@pytest.mark.parametrize("reason", ["", "  ", None], ids=["empty", "blank", "none"])
def test_revoke_requires_reason(store, reason):
    issue_mandate(mandate_spec(), store)
    with pytest.raises(MandateError, match="reason"):
        revoke_mandate(store, "m1", reason)


def test_revoke_unknown_and_twice(store):
    with pytest.raises(MandateError, match="not found"):
        revoke_mandate(store, "nope", "x")
    issue_mandate(mandate_spec(), store)
    revoke_mandate(store, "m1", "x")
    with pytest.raises(MandateError, match="already revoked"):
        revoke_mandate(store, "m1", "x")


def test_status_transitions():
    m = parse_mandate_spec(mandate_spec(), now=T0)
    assert m.status(T0) == "active"
    assert m.status(m.expires_at) == "expired"
    assert m.consume(D("2000")).status(T0) == "exhausted"


# --- consuming ---------------------------------------------------------------- #

def test_authorize_under_mandate_decrements_budget_and_audits(gate, store):
    issue_mandate(mandate_spec(), store)
    order, verdict, _ = check_one(gate)
    ok, reason = d = authorize_under_mandate(order, "m1", store, verdict=verdict)
    assert ok, reason
    assert d.authorization.mode == "mandate" and d.authorization.mandate_id == "m1"
    assert load_mandate(store, "m1").budget_remaining == D("1400")
    rec = [r for r in store.audit.records() if r["kind"] == "mandate_consumed"][-1]
    assert rec["fingerprint"] == verdict.fingerprint
    assert rec["data"]["mandate_id"] == "m1" and rec["data"]["budget_remaining"] == "1400"


def test_mandate_object_accepted_but_store_copy_wins(gate, store):
    m = issue_mandate(mandate_spec(), store)
    order, verdict, _ = check_one(gate)
    stale = m.consume(D("-100000"))  # caller's copy claims a huge budget; ignored
    assert authorize_under_mandate(order, stale, store, verdict=verdict).ok
    assert load_mandate(store, "m1").budget_remaining == D("1400")


@pytest.mark.parametrize(
    "order_kw,spec_kw,match",
    [
        ({"venue": "binance"}, {}, "does not cover venue 'binance'"),
        ({"symbol": "SOL-PERP"}, {}, "does not cover symbol 'SOL-PERP'"),
        ({}, {"sides": ["sell"]}, "does not cover side 'buy'"),
        ({"strategy_id": "strat-z"}, {}, "does not cover strategy 'strat-z'"),
        ({}, {"reduce_only_only": True}, "only covers reduce_only orders"),
        ({}, {"max_order_notional": "500"}, "exceeds mandate max_order_notional 500"),
    ],
    ids=["venue", "symbol", "side", "strategy", "reduce-only-only", "max-order"],
)
def test_mandate_coverage_refusals(gate, store, order_kw, spec_kw, match):
    issue_mandate(mandate_spec(**spec_kw), store)
    order, verdict, _ = check_one(gate, make_order(**order_kw))
    assert verdict.passed, verdict.message
    ok, reason = authorize_under_mandate(order, "m1", store, verdict=verdict)
    assert not ok and match in reason
    assert store.audit.records()[-1]["kind"] == "mandate_refused"


def test_mandate_leverage_refusal(gate, store):
    issue_mandate(mandate_spec(), store)
    order, verdict, _ = check_one(gate, make_order(leverage=D("2")), limits=make_limits(leverage_enabled=True))
    ok, reason = authorize_under_mandate(order, "m1", store, verdict=verdict)
    assert not ok and "exceeds mandate max_leverage 1" in reason


def test_missing_mandate(gate, store):
    order, verdict, _ = check_one(gate)
    ok, reason = authorize_under_mandate(order, "ghost", store, verdict=verdict)
    assert not ok and reason == "mandate 'ghost' does not exist"


def test_max_order_notional_exceeded_by_one_cent(gate, store):
    issue_mandate(mandate_spec(budget_notional="600", max_order_notional="600"), store)
    big = make_order(id="big", quantity=D("0.0100001"), notional=D("600.01"))  # within limit tolerance
    order, verdict, _ = check_one(gate, big)
    assert verdict.passed, verdict.message
    ok, reason = authorize_under_mandate(order, "m1", store, verdict=verdict)
    assert not ok and reason == "order notional 600.01 exceeds mandate max_order_notional 600"


def test_budget_spent_exactly_to_zero(gate, store):
    issue_mandate(mandate_spec(budget_notional="600", max_order_notional="600"), store)
    order, verdict, _ = check_one(gate)
    assert authorize_under_mandate(order, "m1", store, verdict=verdict).ok
    m = load_mandate(store, "m1")
    assert m.budget_remaining == D("0") and m.status(T0) == "exhausted"


def test_budget_exhaustion_by_one_cent(gate, store):
    issue_mandate(mandate_spec(budget_notional="600", max_order_notional="600"), store)
    order_a, verdict_a, _ = check_one(gate, make_order(id="a", quantity=D("0.005"), notional=D("300")))
    assert authorize_under_mandate(order_a, "m1", store, verdict=verdict_a).ok  # 300 left
    order_b, verdict_b, _ = check_one(gate, make_order(id="b", quantity=D("0.0050002"), notional=D("300.01")))
    assert verdict_b.passed, verdict_b.message
    ok, reason = authorize_under_mandate(order_b, "m1", store, verdict=verdict_b)
    assert not ok and reason == "order notional 300.01 exceeds mandate budget_remaining 300"
    assert load_mandate(store, "m1").budget_remaining == D("300")


def test_mandate_cannot_authorize_blocked_order(gate, store):
    issue_mandate(mandate_spec(), store)
    order, verdict, _ = check_one(gate, make_order(quantity=D("0.1"), notional=D("6000")))
    assert verdict.verdict == "BLOCK"
    ok, reason = authorize_under_mandate(order, "m1", store, verdict=verdict)
    assert not ok and "cannot be authorized" in reason
    assert load_mandate(store, "m1").budget_remaining == D("2000")


def test_expired_mandate_refused(gate, store, clock):
    issue_mandate(mandate_spec(expires_at=(T0 + timedelta(seconds=60)).isoformat()), store)
    clock.advance(60)
    order, verdict, _ = check_one(gate)
    ok, reason = authorize_under_mandate(order, "m1", store, verdict=verdict)
    assert not ok and "expired" in reason


def test_revoked_mandate_refused(gate, store):
    issue_mandate(mandate_spec(), store)
    revoke_mandate(store, "m1", "stop")
    order, verdict, _ = check_one(gate)
    ok, reason = authorize_under_mandate(order, "m1", store, verdict=verdict)
    assert not ok and "revoked" in reason


def test_crash_between_budget_write_and_emit_loses_budget_not_duplicates(gate, store, clock):
    issue_mandate(mandate_spec(), store)

    def crash(point):
        raise RuntimeError(f"simulated crash at {point}")

    store.fault_hook = crash
    order = make_order()
    with pytest.raises(RuntimeError, match="after_budget_write"):
        gate.check([order], make_context(), make_limits(), mandate_id="m1")
    store.fault_hook = None

    # Budget is gone, no ticket exists.
    assert load_mandate(store, "m1").budget_remaining == D("1400")
    assert store.tickets() == {}
    auths = store.read("authorizations")
    assert len(auths) == 1

    # Recovery: re-authorizing the same verdict must not consume budget again.
    entry = store.verdict_entry(order.id)
    from tradegate.core.rules import Verdict
    verdict = Verdict.from_dict(entry["verdict"])
    ok, reason = authorize_under_mandate(order, "m1", store, verdict=verdict)
    assert not ok and reason.startswith("already authorized")
    assert load_mandate(store, "m1").budget_remaining == D("1400")
    assert len(store.read("authorizations")) == 1

    # A fresh check within the dedupe window is a duplicate, not a second spend.
    clock.advance(5)
    res = gate.check([make_order(id="o1-retry")], make_context(), make_limits(), mandate_id="m1")
    assert res.verdicts[0].rule_id == "duplicate"
    assert load_mandate(store, "m1").budget_remaining == D("1400")


def test_interactive_cannot_double_authorize_same_verdict(gate, store):
    order, verdict, _ = check_one(gate)
    assert authorize_interactive(order, verdict, "yes", ["BTC-PERP"], store).ok
    ok, reason = authorize_interactive(order, verdict, "yes", ["BTC-PERP"], store)
    assert not ok and reason.startswith("already authorized")
