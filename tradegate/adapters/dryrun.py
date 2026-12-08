"""Dry-run adapter: validates a ticket, logs it, returns a synthetic receipt.
It never contacts a venue. It is the only adapter in this repository.

Validation is defence in depth: a real adapter should make the same checks
before it touches a venue.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from tradegate.adapters.base import Adapter
from tradegate.core import killswitch
from tradegate.core.fingerprint import try_fingerprint
from tradegate.core.tickets import Receipt, Ticket, ticket_recorded


class PlacementRefused(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class DryRunAdapter(Adapter):
    name = "dryrun"

    def __init__(self, store: Any, clock=None):
        self.store = store
        self.clock = clock or store.clock

    def _refuse(self, ticket: Ticket, reason: str, now: datetime) -> PlacementRefused:
        self.store.audit.append("placement_refused", fingerprint=getattr(ticket, "fingerprint", None),
                                data={"ticket_id": getattr(ticket, "ticket_id", None), "reason": reason,
                                      "adapter": self.name}, now=now)
        return PlacementRefused(reason)

    def place(self, ticket: Ticket) -> Receipt:
        now = self.clock()
        with self.store.lock():
            if killswitch.is_engaged(self.store.dir):
                raise self._refuse(ticket, "kill switch engaged: placement halted", now)
            if not isinstance(ticket, Ticket):
                raise self._refuse(ticket, "not a Ticket", now)
            if try_fingerprint(ticket.order) != ticket.fingerprint:
                raise self._refuse(ticket, "ticket order does not match its fingerprint", now)
            if ticket.verdict.fingerprint != ticket.fingerprint or ticket.authorization.fingerprint != ticket.fingerprint:
                raise self._refuse(ticket, "ticket verdict/authorization fingerprint mismatch", now)
            if now > ticket.expires_at:
                raise self._refuse(ticket, f"ticket expired at {ticket.expires_at.isoformat()}", now)
            stored = self.store.get("tickets", ticket.ticket_id)
            if stored is None or not ticket_recorded(self.store, ticket):
                raise self._refuse(ticket, "ticket is not recorded in the state store (forged or altered)", now)
            if stored.get("placed_at"):
                raise self._refuse(ticket, f"ticket {ticket.ticket_id} already placed at {stored['placed_at']} "
                                           "(replay refused)", now)
            receipt = Receipt(
                receipt_id=f"rcpt_{uuid.uuid4().hex[:20]}",
                ticket_id=ticket.ticket_id,
                fingerprint=ticket.fingerprint,
                adapter=self.name,
                status="dry_run_accepted",
                venue_order_ref=f"dryrun-{uuid.uuid4().hex[:12]}",
                placed_at=now,
            )
            stored["placed_at"] = now.isoformat()
            stored["receipt"] = receipt.to_dict()
            self.store.put("tickets", ticket.ticket_id, stored)
            self.store.audit.append("receipt", fingerprint=ticket.fingerprint, data=receipt.to_dict(), now=now)
            return receipt
