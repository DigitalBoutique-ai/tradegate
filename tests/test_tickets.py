"""Phase 4: emit_ticket refusals and the dry-run adapter boundary."""

from __future__ import annotations

import inspect
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from tradegate.adapters import base as adapter_base
from tradegate.adapters.base import Adapter
from tradegate.adapters.dryrun import DryRunAdapter, PlacementRefused
from tradegate.core.authz import Authorization, authorize_interactive, authorize_under_mandate
from tradegate.core.limits import parse_limits
from tradegate.core.mandate import issue_mandate, revoke_mandate
from tradegate.core.rules import BLOCK, Verdict
from tradegate.core.tickets import EmissionRefused, Ticket, emit_ticket
from tests.helpers import T0, check_one, make_context, make_limits, make_order, mandate_spec

LIMITS = parse_limits(make_limits())


def authorized(gate, order=None):
    order, verdict, _ = check_one(gate, order)
    d = authorize_interactive(order, verdict, "yes", [order.symbol], gate.store)
    assert d.ok, d.reason
    return order, verdict, d.authorization


def refused(match, order, verdict, auth, store, limits=LIMITS, code="refused"):
    with pytest.raises(EmissionRefused, match=match) as e:
        emit_ticket(order, verdict, auth, store=store, limits=limits)
    assert e.value.code == code
    assert store.audit.records()[-1]["kind"] == "emission_refused"


def test_emit_happy_path(gate, store):
    order, verdict, auth = authorized(gate)
    t = emit_ticket(order, verdict, auth, store=store, limits=LIMITS)
    assert t.fingerprint == verdict.fingerprint == auth.fingerprint
    assert t.expires_at - t.emitted_at == timedelta(seconds=60)
    assert Ticket.from_dict(t.to_dict()) == t
    assert store.audit.records()[-1]["kind"] == "ticket_emitted"


def test_ticket_ttl_per_venue(gate, store):
    lim = parse_limits(make_limits(ticket_ttl_s={"default": 60, "per_venue": {"hyperliquid": 10}}))
    order, verdict, auth = authorized(gate)
    t = emit_ticket(order, verdict, auth, store=store, limits=lim)
    assert t.expires_at - t.emitted_at == timedelta(seconds=10)


def test_refuse_kill_switch(gate, store):
    order, verdict, auth = authorized(gate)
    (store.dir / "HALT").touch()
    refused("kill switch engaged", order, verdict, auth, store, code="kill_switch")


def test_refuse_blocked_verdict(gate, store):
    order, verdict, auth = authorized(gate)
    refused("verdict is not PASS", order, replace(verdict, verdict=BLOCK, rule_id="denylist"), auth, store)


def test_refuse_mutated_order_with_stale_valid_verdict(gate, store):
    order, verdict, auth = authorized(gate)
    bigger = replace(order, quantity=D("0.02"), notional=D("1200"))
    refused("verdict fingerprint does not match", bigger, verdict, auth, store)


def test_refuse_time_in_force_changed_after_authorization(gate, store):
    order, verdict, auth = authorized(gate)
    refused("verdict fingerprint does not match", replace(order, time_in_force="ioc"), verdict, auth, store)


def test_refuse_verdict_order_id_mismatch(gate, store):
    order, verdict, auth = authorized(gate)
    refused("verdict order_id does not match", replace(order, id="other"), verdict, auth, store)


def test_refuse_fabricated_verdict(gate, store, clock):
    order, verdict, auth = authorized(gate)
    forged = replace(verdict, evaluated_at=verdict.evaluated_at + timedelta(seconds=1))
    refused("verdict is not recorded", order, forged, auth, store)


def test_refuse_expired_verdict(gate, store, clock):
    order, verdict, auth = authorized(gate)
    clock.advance(121)
    refused("verdict expired", order, verdict, auth, store)


def test_verdict_at_exact_ttl_still_valid(gate, store, clock):
    order, verdict, auth = authorized(gate)
    clock.advance(120)
    emit_ticket(order, verdict, auth, store=store, limits=LIMITS)


def test_refuse_authorization_fingerprint_mismatch(gate, store):
    order, verdict, auth = authorized(gate)
    refused("authorization fingerprint does not match", order, verdict, replace(auth, fingerprint="0" * 64), store)


def test_refuse_authorization_order_id_mismatch(gate, store):
    order, verdict, auth = authorized(gate)
    refused("authorization order_id does not match", order, verdict, replace(auth, order_id="zzz"), store)


def test_refuse_authorization_for_different_verdict(gate, store):
    order, verdict, auth = authorized(gate)
    refused("different verdict", order, verdict, replace(auth, verdict_evaluated_at=T0 - timedelta(seconds=5)), store)


def test_refuse_unrecorded_authorization(gate, store):
    order, verdict, auth = authorized(gate)
    refused("authorization is not recorded", order, verdict, replace(auth, authorization_id="auth_forged"), store)


def test_refuse_not_an_authorization(gate, store):
    order, verdict, _ = authorized(gate)
    refused("authorization fingerprint does not match", order, verdict, None, store)


def test_refuse_mandate_revoked_mid_flight(gate, store):
    issue_mandate(mandate_spec(), store)
    order, verdict, _ = check_one(gate)
    d = authorize_under_mandate(order, "m1", store, verdict=verdict)
    assert d.ok
    revoke_mandate(store, "m1", "pulled mid-flight")
    refused("mandate m1 is revoked", order, verdict, d.authorization, store)


def test_refuse_mandate_expired_mid_flight(gate, store, clock):
    issue_mandate(mandate_spec(expires_at=(T0 + timedelta(seconds=30)).isoformat()), store)
    order, verdict, _ = check_one(gate)
    d = authorize_under_mandate(order, "m1", store, verdict=verdict)
    clock.advance(30)
    refused("mandate m1 is expired", order, verdict, d.authorization, store)


def test_refuse_replay_same_authorization(gate, store):
    order, verdict, auth = authorized(gate)
    t = emit_ticket(order, verdict, auth, store=store, limits=LIMITS)
    refused(f"already produced ticket {t.ticket_id}", order, verdict, auth, store)


def test_refuse_second_ticket_for_fingerprint_within_window(gate, store, clock):
    order, verdict, auth = authorized(gate)
    emit_ticket(order, verdict, auth, store=store, limits=LIMITS)
    # A different order id, same economics, authorized separately, ticket still refused.
    clock.advance(2)
    o2 = replace(order, id="o2")
    # A 1s dedupe window at check time lets the duplicate *rule* pass, so the emit guard
    # (300s window in LIMITS) is what must refuse.
    res = gate.check([o2], make_context(), make_limits(dedupe_window_s=1))
    v2 = res.verdicts[0]
    assert v2.passed, v2.message
    a2 = authorize_interactive(o2, v2, "yes", ["BTC-PERP"], store).authorization
    refused("was already emitted", o2, v2, a2, store)


# --- adapter boundary --------------------------------------------------------- #

def test_adapter_base_is_abstract_interface_only():
    assert inspect.isabstract(Adapter)
    assert set(Adapter.__abstractmethods__) == {"place"}
    public = {n for n in vars(adapter_base) if not n.startswith("_")}
    assert public <= {"Adapter", "Receipt", "Ticket", "ABC", "abstractmethod", "annotations"}
    with pytest.raises(TypeError):
        Adapter()  # type: ignore[abstract]


def test_dryrun_places_once_and_refuses_replay(gate, store):
    order, verdict, auth = authorized(gate)
    t = emit_ticket(order, verdict, auth, store=store, limits=LIMITS)
    adapter = DryRunAdapter(store)
    r = adapter.place(t)
    assert r.status == "dry_run_accepted" and r.ticket_id == t.ticket_id and r.fingerprint == t.fingerprint
    assert store.audit.records()[-1]["kind"] == "receipt"
    with pytest.raises(PlacementRefused, match="replay refused"):
        adapter.place(t)
    assert store.audit.records()[-1]["kind"] == "placement_refused"


def test_dryrun_refuses_expired_ticket(gate, store, clock):
    order, verdict, auth = authorized(gate)
    t = emit_ticket(order, verdict, auth, store=store, limits=LIMITS)
    clock.advance(61)
    with pytest.raises(PlacementRefused, match="expired"):
        DryRunAdapter(store).place(t)


def test_dryrun_refuses_when_halted(gate, store):
    order, verdict, auth = authorized(gate)
    t = emit_ticket(order, verdict, auth, store=store, limits=LIMITS)
    (store.dir / "HALT").touch()
    with pytest.raises(PlacementRefused, match="kill switch"):
        DryRunAdapter(store).place(t)


def test_dryrun_refuses_tampered_ticket_order(gate, store):
    order, verdict, auth = authorized(gate)
    t = emit_ticket(order, verdict, auth, store=store, limits=LIMITS)
    with pytest.raises(PlacementRefused, match="does not match its fingerprint"):
        DryRunAdapter(store).place(replace(t, order=replace(order, quantity=D("1"))))


def test_dryrun_refuses_reforged_fingerprint(gate, store):
    order, verdict, auth = authorized(gate)
    t = emit_ticket(order, verdict, auth, store=store, limits=LIMITS)
    from tradegate.core.fingerprint import fingerprint
    evil = replace(order, quantity=D("1"), notional=D("60000"))
    with pytest.raises(PlacementRefused, match="verdict/authorization fingerprint mismatch"):
        DryRunAdapter(store).place(replace(t, order=evil, fingerprint=fingerprint(evil)))


def test_dryrun_refuses_unrecorded_ticket(gate, store):
    order, verdict, auth = authorized(gate)
    t = emit_ticket(order, verdict, auth, store=store, limits=LIMITS)
    with pytest.raises(PlacementRefused, match="not recorded"):
        DryRunAdapter(store).place(replace(t, ticket_id="tkt_forged"))
    with pytest.raises(PlacementRefused, match="not recorded"):
        DryRunAdapter(store).place(replace(t, expires_at=t.expires_at + timedelta(hours=1)))


def test_dryrun_refuses_non_ticket(store):
    with pytest.raises(PlacementRefused, match="not a Ticket"):
        DryRunAdapter(store).place("tkt")  # type: ignore[arg-type]


def test_no_exchange_sdk_or_network_imports_anywhere():
    banned = ("ccxt", "requests", "httpx", "aiohttp", "urllib.request", "socket", "web3", "eth_account",
              "hyperliquid", "binance")
    for path in Path("tradegate").rglob("*.py"):
        text = path.read_text()
        for name in banned:
            assert f"import {name}" not in text and f"from {name}" not in text, f"{path} imports {name}"
