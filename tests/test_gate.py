"""Gate orchestration: store-backed context augmentation and flow edges."""

from __future__ import annotations

from decimal import Decimal as D

from tradegate.core.limits import LimitsError
from tradegate.core.mandate import issue_mandate
from tradegate.core.rules import ContextError
from tests.helpers import make_context, make_limits, make_order, mandate_spec


def _mandate_check(gate, orders, ctx=None, limits=None):
    return gate.check(orders, ctx or make_context(), limits or make_limits(), mandate_id="m1")


def test_store_ticket_counts_override_understated_context(gate, store):
    """FM-9 partial mitigation: a caller reporting 0 orders today can't reset the count."""
    issue_mandate(mandate_spec(), store)
    lim = make_limits(daily_order_count={"per_strategy": 2, "global": 100})
    res = _mandate_check(gate, [make_order(id="a"), make_order(id="b", symbol="ETH-PERP", quantity=D("0.2"),
                                                                limit_price=D("3000"))], limits=lim)
    assert len(res.tickets) == 2
    res = _mandate_check(gate, [make_order(id="c", quantity=D("0.005"), notional=D("300"))], limits=lim)
    assert res.verdicts[0].rule_id == "daily_order_count"
    assert "at 2 orders today" in res.verdicts[0].message


def test_yesterdays_context_still_gets_todays_store_counts(gate, store):
    issue_mandate(mandate_spec(), store)
    lim = make_limits(daily_order_count={"per_strategy": 1, "global": 100})
    assert len(_mandate_check(gate, [make_order(id="a")], limits=lim).tickets) == 1
    stale = make_context(daily={"date": "2026-12-07", "order_counts": {}, "global_count": 0, "realized_pnl": "-9999"})
    res = _mandate_check(gate, [make_order(id="b", quantity=D("0.005"), notional=D("300"))], ctx=stale, limits=lim)
    assert res.verdicts[0].rule_id == "daily_order_count"


def test_store_recent_fingerprints_feed_duplicate_rule(gate, store):
    issue_mandate(mandate_spec(), store)
    assert len(_mandate_check(gate, [make_order(id="a")]).tickets) == 1
    res = _mandate_check(gate, [make_order(id="a-again")])
    assert res.verdicts[0].rule_id == "duplicate" and "already ticketed" in res.verdicts[0].message


def test_check_passes_through_load_errors(gate):
    r1 = gate.check([make_order()], make_context(), LimitsError("bad file"))
    r2 = gate.check([make_order()], ContextError("ctx gone"), make_limits())
    r3 = gate.check([make_order()], None, None)
    assert r1.verdicts[0].rule_id == "limits_unavailable"
    assert r2.verdicts[0].rule_id == "context_unavailable"
    assert r3.verdicts[0].rule_id == "limits_unavailable"
    assert r1.blocked and r1.pending == []


def test_mandate_flow_emission_refused_after_authorization(gate, store):
    issue_mandate(mandate_spec(), store)
    store.fault_hook = lambda point: (store.dir / "HALT").touch()  # halt lands between authorize and emit
    res = _mandate_check(gate, [make_order()])
    assert res.halted and "kill switch" in res.refusals["o1"] and res.tickets == []


def test_approve_with_missing_limits_snapshot_refuses(gate, store):
    res = gate.check([make_order()], make_context(), make_limits())
    store.put("batches", res.batch_id, {"limits": None, "symbols": ["BTC-PERP"], "created_at": "x"})
    out = gate.approve("o1", "yes")
    assert not out.ok and out.code == "refused" and "limits snapshot unavailable" in out.reason


def test_approve_emission_refused_is_reported(gate, store):
    res = gate.check([make_order()], make_context(), make_limits())
    real = store.authorization_recorded
    store.authorization_recorded = lambda a: False  # simulate ledger mismatch at emit
    out = gate.approve("o1", "yes")
    store.authorization_recorded = real
    assert not out.ok and out.code == "refused" and "not recorded" in out.reason


def test_gate_ticket_lookup(gate, store):
    issue_mandate(mandate_spec(), store)
    t = _mandate_check(gate, [make_order()]).tickets[0]
    assert gate.ticket(t.ticket_id) == t
    assert gate.ticket("nope") is None
