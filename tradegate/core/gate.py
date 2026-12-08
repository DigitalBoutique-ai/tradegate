"""Orchestrator over the state store: the flow the CLI and library callers use.

    check  -> evaluate, record verdicts (+ optional mandate authorize + emit)
    approve -> strict interactive approval for one recorded PASS, then emit
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from . import killswitch
from .authz import authorize_interactive, authorize_under_mandate
from .limits import Limits, LimitsError, limits_to_dict, parse_limits
from .orders import Order, order_from_dict, parse_timestamp
from .rules import AccountContext, ContextError, RecentFingerprint, Verdict, evaluate, parse_context
from .state import Clock, StateStore
from .tickets import EmissionRefused, Ticket, emit_ticket


@dataclass
class CheckResult:
    batch_id: str
    verdicts: list[Verdict]
    tickets: list[Ticket] = field(default_factory=list)
    refusals: dict[str, str] = field(default_factory=dict)  # order_id -> reason
    halted: bool = False

    @property
    def blocked(self) -> bool:
        return any(not v.passed for v in self.verdicts)

    @property
    def pending(self) -> list[str]:
        ticketed = {t.order.id for t in self.tickets}
        return [v.order_id for v in self.verdicts if v.passed and v.order_id not in ticketed
                and v.order_id not in self.refusals]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "verdicts": [v.to_dict() for v in self.verdicts],
            "tickets": [t.to_dict() for t in self.tickets],
            "pending_approval": self.pending,
            "refusals": self.refusals,
            "halted": self.halted,
        }


@dataclass
class ApproveResult:
    ok: bool
    reason: str
    ticket: Ticket | None = None
    code: str = "ok"  # ok | rejected | refused | kill_switch | not_found

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "reason": self.reason, "code": self.code,
                "ticket": self.ticket.to_dict() if self.ticket else None}


class Gate:
    def __init__(self, state_dir: str | Path, clock: Clock | None = None):
        self.store = StateStore(state_dir, clock)

    @property
    def clock(self) -> Clock:
        return self.store.clock

    # ----------------------------------------------------------------- check

    def _augment_context(self, ctx: AccountContext, limits: Limits, now: datetime) -> AccountContext:
        """Add the store's own knowledge: recent fingerprints and today's ticket
        counts. Counts only ever go up (max of caller and store)."""
        recent = list(ctx.recent) + [
            RecentFingerprint(r["fingerprint"], r["status"], parse_timestamp(r["at"]))
            for r in self.store.recent_fingerprints(now, limits.dedupe_window_s)
        ]
        today = now.date()
        stored = self.store.tickets_emitted_on(today)
        if ctx.daily_date in (None, today):
            counts = dict(ctx.order_counts)
            global_count = ctx.global_count
            realized = ctx.realized_pnl
        else:
            counts, global_count, realized = {}, 0, Decimal(0)
        for sid, n in stored.items():
            counts[sid] = max(counts.get(sid, 0), n)
        global_count = max(global_count, sum(stored.values()))
        return replace(ctx, recent=tuple(recent), order_counts=counts, global_count=global_count,
                       daily_date=today, realized_pnl=realized)

    def check(self, orders: Iterable[Order], context: Any, limits: Any, *,
              mandate_id: str | None = None) -> CheckResult:
        orders = list(orders)
        now = self.clock()
        lim: Any
        try:
            lim = limits if isinstance(limits, Limits) else (
                limits if isinstance(limits, BaseException) or limits is None else parse_limits(limits))
        except LimitsError as e:
            lim = e
        ctx: Any
        try:
            ctx = context if isinstance(context, BaseException) or context is None else parse_context(context)
        except ContextError as e:
            ctx = e
        if isinstance(lim, Limits) and isinstance(ctx, AccountContext):
            ctx = self._augment_context(ctx, lim, now)

        verdicts = evaluate(orders, ctx, lim, now=now)
        batch_id = f"batch_{uuid.uuid4().hex[:16]}"
        symbols = sorted({o.symbol.strip().upper() for o in orders if isinstance(getattr(o, "symbol", None), str)})
        ttl = lim.verdict_ttl_s if isinstance(lim, Limits) else 0
        store = self.store
        with store.lock():
            store.put("batches", batch_id, {
                "limits": limits_to_dict(lim) if isinstance(lim, Limits) else None,
                "symbols": symbols,
                "created_at": now.isoformat(),
            })
            for o, v in zip(orders, verdicts):
                store.audit.append("proposal", fingerprint=v.fingerprint,
                                   data={"batch_id": batch_id, "order": _safe_order_dict(o)}, now=now)
                store.audit.append("verdict", fingerprint=v.fingerprint, data=v.to_dict(), now=now)
                if v.passed:
                    store.put("verdicts", v.order_id, {
                        "order": o.to_dict(), "verdict": v.to_dict(), "batch_id": batch_id, "verdict_ttl_s": ttl,
                    })
        result = CheckResult(batch_id=batch_id, verdicts=verdicts)
        if mandate_id is not None and isinstance(lim, Limits):
            for o, v in zip(orders, verdicts):
                if v.passed:
                    self._mandate_flow(o, v, mandate_id, lim, result)
        return result

    def _mandate_flow(self, order: Order, verdict: Verdict, mandate_id: str, limits: Limits,
                      result: CheckResult) -> None:
        if killswitch.is_engaged(self.store.dir):
            # Do not burn mandate budget while halted.
            result.refusals[order.id] = "kill switch engaged: ticket emission halted"
            result.halted = True
            return
        decision = authorize_under_mandate(order, mandate_id, self.store, verdict=verdict)
        if not decision.ok:
            result.refusals[order.id] = decision.reason
            return
        if self.store.fault_hook is not None:
            self.store.fault_hook("after_budget_write")
        try:
            result.tickets.append(emit_ticket(order, verdict, decision.authorization, store=self.store,
                                              limits=limits))
        except EmissionRefused as e:
            result.refusals[order.id] = e.reason
            result.halted = result.halted or e.code == "kill_switch"

    # --------------------------------------------------------------- approve

    def approve(self, order_id: str, reply: str) -> ApproveResult:
        store = self.store
        entry = store.verdict_entry(order_id)
        if entry is None:
            return ApproveResult(False, f"no PASS verdict recorded for order '{order_id}'", code="not_found")
        if killswitch.is_engaged(store.dir):
            return ApproveResult(False, "kill switch engaged: ticket emission halted", code="kill_switch")
        order = order_from_dict(entry["order"])
        verdict = Verdict.from_dict(entry["verdict"])
        batch = store.get("batches", entry["batch_id"]) or {}
        try:
            limits = parse_limits(batch.get("limits"))
        except LimitsError as e:
            return ApproveResult(False, f"limits snapshot unavailable: {e}", code="refused")
        decision = authorize_interactive(order, verdict, reply, batch.get("symbols", []), store)
        if not decision.ok:
            return ApproveResult(False, decision.reason, code="rejected")
        try:
            ticket = emit_ticket(order, verdict, decision.authorization, store=store, limits=limits)
        except EmissionRefused as e:
            return ApproveResult(False, e.reason, code=e.code)
        return ApproveResult(True, "approved; ticket emitted", ticket=ticket)

    # ---------------------------------------------------------------- tickets

    def tickets(self) -> list[dict[str, Any]]:
        now = self.clock()
        out = []
        for t in sorted(self.store.tickets().values(), key=lambda t: t["emitted_at"]):
            if t.get("placed_at"):
                status = "placed"
            elif datetime.fromisoformat(t["expires_at"]) < now:
                status = "expired"
            else:
                status = "open"
            out.append({**t, "status": status})
        return out

    def ticket(self, ticket_id: str) -> Ticket | None:
        d = self.store.get("tickets", ticket_id)
        return Ticket.from_dict(d) if d else None


def _sanitize(v: Any) -> Any:
    """Make a possibly-malformed order JSON-safe for the audit log. Floats are
    recorded as a tagged string, never as a JSON number."""
    if isinstance(v, float):
        return f"<float {v!r}>"
    if isinstance(v, dict):
        return {str(k): _sanitize(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_sanitize(x) for x in v]
    if v is None or isinstance(v, (str, int, bool)):
        return v
    if isinstance(v, (Decimal, datetime)):
        return str(v) if isinstance(v, Decimal) else v.isoformat()
    return repr(v)


def _safe_order_dict(o: Any) -> Any:
    return _sanitize(o.to_dict()) if isinstance(o, Order) else repr(o)
