"""Authorization, two modes. See SPEC.md §3 and §5.

Mode A (interactive): ``parse_approval`` is deliberately strict. One "yes"
authorizes one order; anything conditional, plural, or quoting the wrong
amount or symbol is a rejection with a reason the caller shows verbatim.

Mode B (mandate): ``authorize_under_mandate`` substitutes a pre-issued,
bounded, expiring mandate for the human yes. It never widens a rule: it needs
a recorded PASS verdict for the exact fingerprint. The budget is decremented
and written (fsync) *before* the caller can emit a ticket.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from .audit import jsonable
from .fingerprint import try_fingerprint
from .mandate import Mandate, load_mandate
from .orders import Order, parse_timestamp
from .rules import PASS, Verdict

APPROVE_WORDS = ("yes", "y")
BATCH_WORDS = frozenset({"all", "every", "everything", "rest", "remaining", "them", "both", "batch", "each"})
HEDGE_WORDS = frozenset({"no", "not", "don't", "dont", "wait", "cancel", "stop", "but", "maybe", "later",
                         "hold", "unless", "if"})
QUOTE_SUFFIXES = ("USDT", "USDC", "BUSD", "USD", "PERP")

_WORD_RE = re.compile(r"[a-z]+(?:'[a-z]+)?")
_TOKEN_RE = re.compile(r"[A-Za-z0-9$]+(?:[-/_:.,][A-Za-z0-9]+)*")
_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_THOUSANDS_RE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?")


# --------------------------------------------------------------------------- #
# Authorization record
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Authorization:
    authorization_id: str
    order_id: str
    fingerprint: str
    strategy_id: str
    mode: str  # "interactive" | "mandate"
    mandate_id: str | None
    reply: str | None
    approved_at: datetime
    verdict_evaluated_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "authorization_id": self.authorization_id,
            "order_id": self.order_id,
            "fingerprint": self.fingerprint,
            "strategy_id": self.strategy_id,
            "mode": self.mode,
            "mandate_id": self.mandate_id,
            "reply": self.reply,
            "approved_at": self.approved_at.isoformat(),
            "verdict_evaluated_at": self.verdict_evaluated_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Authorization":
        return cls(
            authorization_id=d["authorization_id"],
            order_id=d["order_id"],
            fingerprint=d["fingerprint"],
            strategy_id=d["strategy_id"],
            mode=d["mode"],
            mandate_id=d["mandate_id"],
            reply=d["reply"],
            approved_at=parse_timestamp(d["approved_at"]),
            verdict_evaluated_at=parse_timestamp(d["verdict_evaluated_at"]),
        )


class AuthzDecision(tuple):
    """``(ok, reason)`` that also carries ``.authorization`` when ok."""

    def __new__(cls, ok: bool, reason: str, authorization: Authorization | None = None):
        obj = super().__new__(cls, (ok, reason))
        obj.authorization = authorization
        return obj

    @property
    def ok(self) -> bool:
        return self[0]

    @property
    def reason(self) -> str:
        return self[1]


# --------------------------------------------------------------------------- #
# Mode A: strict approval parsing
# --------------------------------------------------------------------------- #


def symbol_aliases(symbol: str) -> set[str]:
    """Lowercase names a human might use for ``symbol``: the full symbol, the
    part before a separator, and the symbol with a quote suffix removed."""
    s = symbol.strip().upper()
    aliases = {s}
    for sep in "-/_:":
        if sep in s:
            aliases.add(s.split(sep, 1)[0])
    for suffix in QUOTE_SUFFIXES:
        if s.endswith(suffix) and len(s) > len(suffix):
            aliases.add(s[: -len(suffix)].rstrip("-/_:"))
    return {a.lower() for a in aliases if a}


def _fmt_amounts(order: Order) -> str:
    parts = [f"quantity {order.quantity}", f"notional {order.notional}"]
    if order.limit_price is not None:
        parts.append(f"limit price {order.limit_price}")
    return ", ".join(parts)


def parse_approval(reply: Any, order: Order, batch_symbols: Iterable[str]) -> tuple[bool, str]:
    """Return ``(True, "approved")`` or ``(False, reason)``. See SPEC.md §5."""
    if not isinstance(reply, str) or not reply.strip():
        return False, "empty reply: type 'yes' to approve this one order"
    text = reply.replace("’", "'").replace("‘", "'")
    first_raw = text.split()[0]
    first = first_raw.rstrip(".,!").lower()
    if first not in APPROVE_WORDS:
        return False, f"reply must start with 'yes' or 'y'; got '{first_raw}'"

    lower = text.lower()
    batch_hits = sorted(set(_WORD_RE.findall(lower)) & BATCH_WORDS)
    if batch_hits:
        return False, (f"reply contains batch word '{batch_hits[0]}': one yes authorizes exactly one order, "
                       "approve each order separately")

    rest = lower.split(None, 1)[1] if len(lower.split(None, 1)) > 1 else ""
    hedges = [w for w in _WORD_RE.findall(rest) if w in HEDGE_WORDS]
    if hedges:
        return False, f"reply contains '{hedges[0]}' after the yes: a conditional yes is not a yes, ask again"

    order_symbol = order.symbol.strip().upper()
    alias_map: dict[str, set[str]] = {}
    for sym in {order_symbol, *(s.strip().upper() for s in batch_symbols)}:
        for alias in symbol_aliases(sym):
            alias_map.setdefault(alias, set()).add(sym)

    named: set[str] = set()
    symbol_tokens: list[str] = []
    for tok in _TOKEN_RE.findall(text):
        key = tok.lower()
        if key in alias_map:
            named |= alias_map[key]
            symbol_tokens.append(tok)
        elif tok.isalpha() and tok.isupper() and 2 <= len(tok) <= 10 and tok not in ("YES", "Y"):
            return False, f"reply names '{tok}', which is not this order's symbol {order_symbol}"
    others = sorted(named - {order_symbol})
    if others:
        return False, (f"reply names {', '.join(others)} from the batch; this order is {order_symbol}. "
                       f"Name only {order_symbol} (use the full symbol if two share a base)")

    scrubbed = text
    for tok in symbol_tokens:
        scrubbed = scrubbed.replace(tok, " ")
    amounts = {order.quantity, order.notional}
    if order.limit_price is not None:
        amounts.add(order.limit_price)
    for raw in _NUMBER_RE.findall(scrubbed):
        num = raw.rstrip(",")
        if "," in num and not _THOUSANDS_RE.fullmatch(num):
            return False, f"number '{num}' is ambiguous (commas are only accepted as thousands separators)"
        try:
            value = Decimal(num.replace(",", ""))
        except InvalidOperation:  # pragma: no cover - regex only yields digit strings
            return False, f"number '{num}' could not be read"
        if value not in amounts:
            return False, f"number {num} does not match this order ({_fmt_amounts(order)})"
    return True, "approved"


# --------------------------------------------------------------------------- #
# Shared verdict checks
# --------------------------------------------------------------------------- #


def _verdict_problem(order: Order, verdict: Verdict, store: Any, now: datetime) -> str | None:
    if not isinstance(verdict, Verdict) or verdict.verdict != PASS:
        rule = getattr(verdict, "rule_id", None)
        return f"verdict is not PASS (rule {rule}): a BLOCKed order cannot be authorized"
    fp = try_fingerprint(order)
    if fp is None or verdict.fingerprint != fp:
        return "verdict fingerprint does not match this order"
    if verdict.order_id != order.id:
        return "verdict order_id does not match this order"
    entry = store.verdict_entry(order.id)
    if entry is None or entry.get("verdict") != jsonable(verdict.to_dict()):
        return "verdict is not recorded in the state store"
    ttl = entry.get("verdict_ttl_s")
    if not isinstance(ttl, int) or now - verdict.evaluated_at > timedelta(seconds=ttl):
        return f"verdict expired (evaluated {verdict.evaluated_at.isoformat()}, ttl {ttl}s): re-run check"
    existing = store.authorization_for_verdict(order.id, fp, verdict.evaluated_at.isoformat())
    if existing is not None:
        return f"already authorized ({existing['authorization_id']}): one verdict, one authorization"
    return None


def _new_authorization(order: Order, verdict: Verdict, *, mode: str, mandate_id: str | None,
                       reply: str | None, now: datetime) -> Authorization:
    return Authorization(
        authorization_id=f"auth_{uuid.uuid4().hex[:20]}",
        order_id=order.id,
        fingerprint=verdict.fingerprint,
        strategy_id=order.strategy_id,
        mode=mode,
        mandate_id=mandate_id,
        reply=reply,
        approved_at=now,
        verdict_evaluated_at=verdict.evaluated_at,
    )


# --------------------------------------------------------------------------- #
# Mode A: record an interactive authorization
# --------------------------------------------------------------------------- #


def authorize_interactive(order: Order, verdict: Verdict, reply: str, batch_symbols: Iterable[str], store: Any,
                          *, now: datetime | None = None) -> AuthzDecision:
    now = now or store.clock()
    with store.lock():
        problem = _verdict_problem(order, verdict, store, now)
        if problem is None:
            ok, reason = parse_approval(reply, order, batch_symbols)
            if not ok:
                problem = reason
        if problem is not None:
            store.audit.append("approval_rejected", fingerprint=try_fingerprint(order),
                               data={"order_id": order.id, "reply": reply, "reason": problem}, now=now)
            return AuthzDecision(False, problem)
        auth = _new_authorization(order, verdict, mode="interactive", mandate_id=None, reply=reply, now=now)
        store.put("authorizations", auth.authorization_id, auth.to_dict())
        store.audit.append("authorization", fingerprint=auth.fingerprint, data=auth.to_dict(), now=now)
        return AuthzDecision(True, "approved", auth)


# --------------------------------------------------------------------------- #
# Mode B: mandate
# --------------------------------------------------------------------------- #


def mandate_coverage_problem(order: Order, m: Mandate, now: datetime) -> str | None:
    status = m.status(now)
    if status == "revoked":
        return f"mandate {m.mandate_id} was revoked at {m.revoked_at.isoformat()}"
    if status == "expired":
        return f"mandate {m.mandate_id} expired at {m.expires_at.isoformat()}"
    if order.canonical_venue not in m.venues:
        return f"mandate {m.mandate_id} does not cover venue '{order.canonical_venue}'"
    if order.canonical_symbol not in m.symbols:
        return f"mandate {m.mandate_id} does not cover symbol '{order.canonical_symbol}'"
    if order.side not in m.sides:
        return f"mandate {m.mandate_id} does not cover side '{order.side}'"
    if order.strategy_id not in m.strategy_ids:
        return f"mandate {m.mandate_id} does not cover strategy '{order.strategy_id}'"
    if order.leverage > m.max_leverage:
        return f"order leverage {order.leverage} exceeds mandate max_leverage {m.max_leverage}"
    if m.reduce_only_only and not order.reduce_only:
        return f"mandate {m.mandate_id} only covers reduce_only orders"
    if order.notional > m.max_order_notional:
        return f"order notional {order.notional} exceeds mandate max_order_notional {m.max_order_notional}"
    if order.notional > m.budget_remaining:
        return f"order notional {order.notional} exceeds mandate budget_remaining {m.budget_remaining}"
    return None


def authorize_under_mandate(order: Order, mandate: Mandate | str, state: Any, *, verdict: Verdict,
                            now: datetime | None = None) -> AuthzDecision:
    """Write-then-emit: on success the decremented budget and the authorization
    are durably written before this returns; the caller emits afterwards."""
    store = state
    now = now or store.clock()
    mandate_id = mandate if isinstance(mandate, str) else getattr(mandate, "mandate_id", None)
    with store.lock():
        problem = _verdict_problem(order, verdict, store, now)
        current = load_mandate(store, mandate_id) if isinstance(mandate_id, str) else None
        if problem is None and current is None:
            problem = f"mandate '{mandate_id}' does not exist"
        if problem is None:
            problem = mandate_coverage_problem(order, current, now)
        if problem is not None:
            store.audit.append("mandate_refused", fingerprint=try_fingerprint(order),
                               data={"order_id": order.id, "mandate_id": mandate_id, "reason": problem}, now=now)
            return AuthzDecision(False, problem)

        consumed = current.consume(order.notional)
        auth = _new_authorization(order, verdict, mode="mandate", mandate_id=consumed.mandate_id, reply=None,
                                  now=now)
        # Write order matters: budget first. A crash after this line loses the
        # budget; it can never yield a second authorization for this verdict.
        store.put("mandates", consumed.mandate_id, consumed.to_dict())
        store.put("authorizations", auth.authorization_id, auth.to_dict())
        store.audit.append("mandate_consumed", fingerprint=auth.fingerprint,
                           data={"mandate_id": consumed.mandate_id, "authorization_id": auth.authorization_id,
                                 "order_id": order.id, "notional": order.notional,
                                 "budget_remaining": consumed.budget_remaining}, now=now)
        return AuthzDecision(True, f"authorized under mandate {consumed.mandate_id}; "
                                   f"budget_remaining {consumed.budget_remaining}", auth)
