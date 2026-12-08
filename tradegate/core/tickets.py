"""Tickets: the only thing an adapter may execute. See SPEC.md §4.

``emit_ticket`` refuses (raises ``EmissionRefused``) unless the order, the PASS
verdict and the authorization all bind to the same fingerprint, the verdict is
fresh and recorded, the authorization is recorded and unused, any mandate
behind it is still live, and the kill switch is not engaged.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from . import killswitch
from .audit import jsonable
from .authz import Authorization
from .fingerprint import try_fingerprint
from .limits import Limits
from .mandate import load_mandate
from .orders import Order, order_from_dict, parse_timestamp
from .rules import PASS, Verdict


class EmissionRefused(RuntimeError):
    def __init__(self, reason: str, *, code: str = "refused"):
        super().__init__(reason)
        self.reason = reason
        self.code = code  # "kill_switch" | "refused"


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    order: Order
    fingerprint: str
    verdict: Verdict
    authorization: Authorization
    emitted_at: datetime
    expires_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "order": self.order.to_dict(),
            "fingerprint": self.fingerprint,
            "verdict": self.verdict.to_dict(),
            "authorization": self.authorization.to_dict(),
            "emitted_at": self.emitted_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Ticket":
        return cls(
            ticket_id=d["ticket_id"],
            order=order_from_dict(d["order"]),
            fingerprint=d["fingerprint"],
            verdict=Verdict.from_dict(d["verdict"]),
            authorization=Authorization.from_dict(d["authorization"]),
            emitted_at=parse_timestamp(d["emitted_at"]),
            expires_at=parse_timestamp(d["expires_at"]),
        )


@dataclass(frozen=True)
class Receipt:
    receipt_id: str
    ticket_id: str
    fingerprint: str
    adapter: str
    status: str
    venue_order_ref: str | None
    placed_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "ticket_id": self.ticket_id,
            "fingerprint": self.fingerprint,
            "adapter": self.adapter,
            "status": self.status,
            "venue_order_ref": self.venue_order_ref,
            "placed_at": self.placed_at.isoformat(),
        }


def _refuse(store: Any, order: Any, reason: str, now: datetime, code: str = "refused") -> EmissionRefused:
    store.audit.append("emission_refused", fingerprint=try_fingerprint(order),
                       data={"order_id": getattr(order, "id", None), "reason": reason, "code": code}, now=now)
    return EmissionRefused(reason, code=code)


def _prior_ticket_problem(store: Any, fp: str, verdict: Verdict, authorization: Authorization,
                          limits: Limits, now: datetime) -> str | None:
    window = timedelta(seconds=limits.dedupe_window_s)
    v_at = verdict.evaluated_at.isoformat()
    for t in store.tickets().values():
        if t["authorization"]["authorization_id"] == authorization.authorization_id:
            return f"authorization {authorization.authorization_id} already produced ticket {t['ticket_id']}"
        if t["verdict"]["order_id"] == verdict.order_id and t["verdict"]["evaluated_at"] == v_at \
                and t["fingerprint"] == fp:
            return f"verdict for order '{verdict.order_id}' already produced ticket {t['ticket_id']}"
        if t["fingerprint"] == fp and now - parse_timestamp(t["emitted_at"]) <= window:
            return (f"a ticket for fingerprint {fp[:12]} was already emitted at {t['emitted_at']} "
                    f"({t['ticket_id']})")
    return None


def emit_ticket(order: Order, verdict: Verdict, authorization: Authorization, *, store: Any, limits: Limits,
                now: datetime | None = None) -> Ticket:
    now = now or store.clock()
    with store.lock():
        # 1. kill switch
        if killswitch.is_engaged(store.dir):
            raise _refuse(store, order, "kill switch engaged: ticket emission halted", now, code="kill_switch")
        # 2. verdict is PASS
        if not isinstance(verdict, Verdict) or verdict.verdict != PASS:
            raise _refuse(store, order, f"verdict is not PASS (rule {getattr(verdict, 'rule_id', None)})", now)
        # 3. verdict binds this order
        fp = try_fingerprint(order)
        if fp is None or verdict.fingerprint != fp:
            raise _refuse(store, order, "verdict fingerprint does not match order fingerprint "
                                        "(order changed after evaluation)", now)
        if verdict.order_id != order.id:
            raise _refuse(store, order, "verdict order_id does not match order id", now)
        # 4. verdict recorded
        if not store.verdict_recorded(verdict):
            raise _refuse(store, order, "verdict is not recorded in the state store", now)
        # 5. verdict fresh
        if now - verdict.evaluated_at > timedelta(seconds=limits.verdict_ttl_s):
            raise _refuse(store, order, f"verdict expired: evaluated {verdict.evaluated_at.isoformat()}, "
                                        f"ttl {limits.verdict_ttl_s}s", now)
        # 6. authorization binds this order
        if not isinstance(authorization, Authorization) or authorization.fingerprint != fp:
            raise _refuse(store, order, "authorization fingerprint does not match order fingerprint", now)
        if authorization.order_id != order.id:
            raise _refuse(store, order, "authorization order_id does not match order id", now)
        if authorization.verdict_evaluated_at != verdict.evaluated_at:
            raise _refuse(store, order, "authorization was granted against a different verdict", now)
        # 7. authorization recorded
        if not store.authorization_recorded(authorization):
            raise _refuse(store, order, "authorization is not recorded in the state store", now)
        # 8. mandate still live
        if authorization.mode == "mandate":
            m = load_mandate(store, authorization.mandate_id)
            status = m.status(now) if m else "missing"
            if status in ("revoked", "expired", "missing"):
                raise _refuse(store, order, f"mandate {authorization.mandate_id} is {status}: "
                                            "authorization no longer valid", now)
        # 9-10. single use / replay
        problem = _prior_ticket_problem(store, fp, verdict, authorization, limits, now)
        if problem:
            raise _refuse(store, order, problem, now)

        ticket = Ticket(
            ticket_id=f"tkt_{uuid.uuid4().hex[:20]}",
            order=order,
            fingerprint=fp,
            verdict=verdict,
            authorization=authorization,
            emitted_at=now,
            expires_at=now + timedelta(seconds=limits.ticket_ttl_s(order.canonical_venue)),
        )
        store.put("tickets", ticket.ticket_id, ticket.to_dict())
        store.audit.append("ticket_emitted", fingerprint=fp,
                           data={"ticket_id": ticket.ticket_id, "order_id": order.id,
                                 "authorization_id": authorization.authorization_id,
                                 "expires_at": ticket.expires_at}, now=now)
        return ticket


def ticket_recorded(store: Any, ticket: Ticket) -> bool:
    stored = store.get("tickets", ticket.ticket_id)
    if stored is None:
        return False
    stored = {k: v for k, v in stored.items() if k not in ("placed_at", "receipt")}
    return stored == jsonable(ticket.to_dict())
