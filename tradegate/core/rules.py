"""Rules engine. See SPEC.md §2.

``evaluate(orders, context, limits, now=...) -> list[Verdict]``

Orders are evaluated in submitted sequence against a *simulated* copy of the
account. Each PASS is applied to the simulation at its worst plausible price
before the next order is evaluated, so a batch that is individually fine but
collectively over a limit is caught. First failing rule wins.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Context, Decimal, InvalidOperation, localcontext
from typing import Any, Iterable

from .fingerprint import FingerprintError, canonical_decimal, try_fingerprint
from .limits import Limits, LimitsError, parse_limits
from .orders import JsonNumber, Order, parse_timestamp, validate_order

PASS = "PASS"
BLOCK = "BLOCK"

RULE_IDS = (
    "limits_unavailable",
    "context_unavailable",
    "malformed",
    "denylist",
    "duplicate",
    "leverage_requires_opt_in",
    "max_leverage",
    "min_order_notional",
    "max_order_notional",
    "slippage_band",
    "daily_order_count",
    "daily_realized_loss",
    "max_position_pct",
    "max_venue_exposure_pct",
    "cash_buffer",
)

BATCH_RULES = RULE_IDS[:2]
PER_ORDER_RULES = RULE_IDS[2:]

_BPS = Decimal(10000)
_HUNDRED = Decimal(100)
_ZERO = Decimal(0)
_CALC = Context(prec=50)


# --------------------------------------------------------------------------- #
# Verdict
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Verdict:
    order_id: str
    fingerprint: str | None
    verdict: str
    rule_id: str | None
    message: str
    evaluated_at: datetime

    @property
    def passed(self) -> bool:
        return self.verdict == PASS

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "fingerprint": self.fingerprint,
            "verdict": self.verdict,
            "rule_id": self.rule_id,
            "message": self.message,
            "evaluated_at": self.evaluated_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Verdict":
        return cls(
            order_id=d["order_id"],
            fingerprint=d["fingerprint"],
            verdict=d["verdict"],
            rule_id=d["rule_id"],
            message=d["message"],
            evaluated_at=parse_timestamp(d["evaluated_at"]),
        )


# --------------------------------------------------------------------------- #
# Context
# --------------------------------------------------------------------------- #


class ContextError(ValueError):
    """The account context is missing or invalid."""


@dataclass(frozen=True)
class Mark:
    price: Decimal
    at: datetime


@dataclass(frozen=True)
class RecentFingerprint:
    fingerprint: str
    status: str
    at: datetime


@dataclass(frozen=True)
class AccountContext:
    equity: Decimal
    free_collateral: Decimal
    positions: dict[str, Decimal] = field(default_factory=dict)  # key -> signed qty
    position_prices: dict[str, Decimal] = field(default_factory=dict)  # key -> mark_price
    marks: dict[str, Mark] = field(default_factory=dict)
    daily_date: date | None = None
    order_counts: dict[str, int] = field(default_factory=dict)
    global_count: int = 0
    realized_pnl: Decimal = _ZERO
    recent: tuple[RecentFingerprint, ...] = ()


def _key(venue: str, symbol: str) -> str:
    return f"{venue.strip().lower()}:{symbol.strip().upper()}"


def _norm_key(k: str) -> str:
    if not isinstance(k, str) or ":" not in k:
        raise ContextError(f"mark key {k!r} must be 'venue:SYMBOL'")
    venue, symbol = k.split(":", 1)
    return _key(venue, symbol)


def _cdec(v: Any, where: str, *, positive: bool = False, allow_negative: bool = False) -> Decimal:
    if type(v) is not str:
        raise ContextError(f"{where} must be a decimal string, got {type(v).__name__}")
    try:
        d = Decimal(v.strip())
        canonical_decimal(d, where)
    except (InvalidOperation, FingerprintError):
        raise ContextError(f"{where} is not a valid decimal: {v!r}") from None
    if positive and d <= 0:
        raise ContextError(f"{where} must be > 0")
    if not allow_negative and d < 0:
        raise ContextError(f"{where} must be >= 0")
    return d


def _cts(v: Any, where: str) -> datetime:
    dt = parse_timestamp(v)
    if not isinstance(dt, datetime) or dt.tzinfo is None:
        raise ContextError(f"{where} must be a timezone-aware ISO-8601 timestamp")
    return dt


def _cint(v: Any, where: str) -> int:
    if isinstance(v, JsonNumber) and v.isdigit():
        v = int(v)
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ContextError(f"{where} must be a non-negative integer")
    return v


def parse_context(raw: Any) -> AccountContext:
    if isinstance(raw, AccountContext):
        return raw
    if not isinstance(raw, dict):
        raise ContextError("context must be an object")
    for k in ("equity", "free_collateral"):
        if k not in raw:
            raise ContextError(f"context missing required key: {k}")
    equity = _cdec(raw["equity"], "context.equity", positive=True)
    free = _cdec(raw["free_collateral"], "context.free_collateral")

    positions: dict[str, Decimal] = {}
    prices: dict[str, Decimal] = {}
    pos_list = raw.get("positions", [])
    if not isinstance(pos_list, list):
        raise ContextError("context.positions must be a list")
    for i, p in enumerate(pos_list):
        where = f"context.positions[{i}]"
        if not isinstance(p, dict) or not all(k in p for k in ("venue", "symbol", "quantity", "mark_price")):
            raise ContextError(f"{where} needs venue, symbol, quantity, mark_price")
        if type(p["venue"]) is not str or type(p["symbol"]) is not str:
            raise ContextError(f"{where} venue/symbol must be strings")
        k = _key(p["venue"], p["symbol"])
        positions[k] = positions.get(k, _ZERO) + _cdec(p["quantity"], f"{where}.quantity", allow_negative=True)
        prices[k] = _cdec(p["mark_price"], f"{where}.mark_price", positive=True)

    marks: dict[str, Mark] = {}
    marks_raw = raw.get("marks", {})
    if not isinstance(marks_raw, dict):
        raise ContextError("context.marks must be an object")
    for k, m in marks_raw.items():
        where = f"context.marks[{k!r}]"
        if not isinstance(m, dict) or "price" not in m or "at" not in m:
            raise ContextError(f"{where} needs price and at")
        marks[_norm_key(k)] = Mark(_cdec(m["price"], f"{where}.price", positive=True), _cts(m["at"], f"{where}.at"))

    daily = raw.get("daily", {})
    if not isinstance(daily, dict):
        raise ContextError("context.daily must be an object")
    daily_date = None
    if "date" in daily:
        try:
            daily_date = date.fromisoformat(daily["date"])
        except (TypeError, ValueError):
            raise ContextError("context.daily.date must be YYYY-MM-DD") from None
    counts_raw = daily.get("order_counts", {})
    if not isinstance(counts_raw, dict):
        raise ContextError("context.daily.order_counts must be an object")
    counts = {str(s): _cint(n, f"context.daily.order_counts[{s!r}]") for s, n in counts_raw.items()}
    global_count = _cint(daily.get("global_count", 0), "context.daily.global_count")
    realized = _cdec(daily.get("realized_pnl", "0"), "context.daily.realized_pnl", allow_negative=True)

    recent_raw = raw.get("recent", [])
    if not isinstance(recent_raw, list):
        raise ContextError("context.recent must be a list")
    recent = []
    for i, r in enumerate(recent_raw):
        where = f"context.recent[{i}]"
        if not isinstance(r, dict) or type(r.get("fingerprint")) is not str:
            raise ContextError(f"{where} needs a fingerprint string")
        recent.append(RecentFingerprint(r["fingerprint"], str(r.get("status", "authorized")), _cts(r.get("at"), f"{where}.at")))

    return AccountContext(
        equity=equity,
        free_collateral=free,
        positions=positions,
        position_prices=prices,
        marks=marks,
        daily_date=daily_date,
        order_counts=counts,
        global_count=global_count,
        realized_pnl=realized,
        recent=tuple(recent),
    )


# --------------------------------------------------------------------------- #
# Simulation
# --------------------------------------------------------------------------- #


@dataclass
class _Sim:
    equity: Decimal
    free_collateral: Decimal
    positions: dict[str, Decimal]
    prices: dict[str, Decimal]
    counts: dict[str, int]
    global_count: int
    batch_fps: dict[str, str]  # fingerprint -> order_id

    def exposure(self, venue: str | None = None) -> Decimal:
        total = _ZERO
        for k, q in self.positions.items():
            if venue is None or k.split(":", 1)[0] == venue:
                total += abs(q) * self.prices.get(k, _ZERO)
        return total


def _fmt(d: Decimal, places: int = 8) -> str:
    q = d.quantize(Decimal(1).scaleb(-places))
    s = format(q.normalize(), "f")
    return "0" if s in ("-0", "") else s


def _fmt2(d: Decimal) -> str:
    return format(d.quantize(Decimal("0.01")), "f")


def _age_s(now: datetime, then: datetime) -> int:
    return (now - then) // timedelta(seconds=1)


def _worst_price(order: Order, sim: _Sim, ctx: AccountContext, limits: Limits) -> Decimal | None:
    mark = ctx.marks.get(order.key)
    if order.order_type == "market":
        if mark is None:
            return None
        return mark.price * (1 + limits.slippage_band_bps / _BPS)
    lp = order.limit_price
    return max(lp, mark.price) if mark is not None else lp


# --------------------------------------------------------------------------- #
# Per-order evaluation
# --------------------------------------------------------------------------- #


def _block(rule_id: str, message: str) -> tuple[str, str]:
    return rule_id, f"BLOCK {rule_id}: {message}"


def _evaluate_one(order: Order, fp: str | None, sim: _Sim, ctx: AccountContext, limits: Limits,
                  now: datetime) -> tuple[str, str] | None:
    # 1. malformed
    problems = validate_order(order, limits.venues)
    if not problems and fp is None:  # pragma: no cover - validate_order covers every fingerprint failure
        problems = ["order: cannot be fingerprinted"]
    if problems:
        return _block("malformed", problems[0])
    key = order.key
    current = sim.positions.get(key, _ZERO)
    signed = order.quantity if order.side == "buy" else -order.quantity
    new = current + signed
    increasing = abs(new) > abs(current)

    if order.order_type == "limit":
        implied = order.quantity * order.limit_price
        if abs(order.notional - implied) * _BPS > implied * limits.limit_price_tolerance_bps:
            return _block("malformed", f"notional: notional {_fmt(order.notional)} != quantity × limit_price "
                                       f"{_fmt(implied)} beyond {_fmt(limits.limit_price_tolerance_bps)} bps")
    if order.reduce_only:
        reduces = (current > 0 and order.side == "sell") or (current < 0 and order.side == "buy")
        if not reduces or order.quantity > abs(current):
            return _block("malformed", "reduce_only: reduce_only order would increase position")

    # 2. denylist
    if order.canonical_venue in limits.denylist_venues:
        return _block("denylist", f"venue '{order.canonical_venue}' is on the denylist")
    if order.canonical_symbol in limits.denylist_symbols:
        return _block("denylist", f"symbol '{order.canonical_symbol}' is on the denylist")

    # 3. duplicate
    if fp in sim.batch_fps:
        return _block("duplicate", f"fingerprint {fp[:12]} already passed earlier in this batch as order "
                                   f"'{sim.batch_fps[fp]}'")
    window = timedelta(seconds=limits.dedupe_window_s)
    for r in ctx.recent:
        if r.fingerprint == fp and now - r.at <= window:
            return _block("duplicate", f"fingerprint {fp[:12]} already {r.status} at {r.at.isoformat()} "
                                       f"(window {limits.dedupe_window_s}s)")

    # 4. leverage_requires_opt_in
    if order.leverage > 1 and not limits.leverage_enabled:
        return _block("leverage_requires_opt_in", f"leverage {_fmt(order.leverage)} > 1 and leverage_enabled is false")

    # 5. max_leverage (per order)
    if order.leverage > limits.max_order_leverage:
        return _block("max_leverage", f"order leverage {_fmt(order.leverage)} exceeds max_order_leverage "
                                      f"{_fmt(limits.max_order_leverage)}")

    # 6. min_order_notional
    if order.notional < limits.min_order_notional:
        return _block("min_order_notional", f"notional {_fmt(order.notional)} below floor "
                                            f"{_fmt(limits.min_order_notional)}")

    # 7. max_order_notional
    wp = _worst_price(order, sim, ctx, limits)
    wn = order.quantity * wp if wp is not None else order.notional
    n = max(order.notional, wn)
    if n > limits.max_order_notional:
        return _block("max_order_notional", f"notional {_fmt(n)} exceeds ceiling {_fmt(limits.max_order_notional)}")

    # 8. slippage_band (market orders)
    if order.order_type == "market":
        mark = ctx.marks.get(key)
        if mark is None:
            return _block("slippage_band", f"no mark for {key}")
        age = _age_s(now, mark.at)
        if now - mark.at > timedelta(seconds=limits.max_mark_age_s):
            return _block("slippage_band", f"mark for {key} is {age}s old (max {limits.max_mark_age_s}s)")
        ref = order.notional / order.quantity
        bps = abs(ref - mark.price) / mark.price * _BPS
        if bps > limits.slippage_band_bps:
            return _block("slippage_band", f"reference price {_fmt(ref)} is {_fmt2(bps)} bps from mark "
                                           f"{_fmt(mark.price)} (band {_fmt(limits.slippage_band_bps)} bps)")

    # 9. daily_order_count
    s_count = sim.counts.get(order.strategy_id, 0)
    if s_count >= limits.daily_order_count_per_strategy:
        return _block("daily_order_count", f"strategy '{order.strategy_id}' at {s_count} orders today "
                                           f"(limit {limits.daily_order_count_per_strategy})")
    if sim.global_count >= limits.daily_order_count_global:
        return _block("daily_order_count", f"global at {sim.global_count} orders today "
                                           f"(limit {limits.daily_order_count_global})")

    # 10. daily_realized_loss
    loss = -ctx.realized_pnl if ctx.realized_pnl < 0 and _is_today(ctx, now) else _ZERO
    if not order.reduce_only and loss > 0 and loss >= limits.daily_realized_loss:
        return _block("daily_realized_loss", f"realized loss {_fmt(loss)} has reached limit "
                                             f"{_fmt(limits.daily_realized_loss)}; only reduce_only orders permitted")

    # 11-14. exposure rules, risk-increasing orders only
    valuation = max(p for p in (sim.prices.get(key), wp, _mark_price(ctx, key)) if p is not None)
    if increasing:
        venue = order.canonical_venue
        prices_after = dict(sim.prices)
        prices_after[key] = valuation
        positions_after = dict(sim.positions)
        positions_after[key] = new
        after = _Sim(sim.equity, sim.free_collateral, positions_after, prices_after, {}, 0, {})

        pos_pct = abs(new) * valuation / sim.equity * _HUNDRED
        if pos_pct > limits.max_position_pct:
            return _block("max_position_pct", f"{key} would be {_fmt2(pos_pct)}% of equity after fill "
                                              f"(cap {_fmt2(limits.max_position_pct)}%)")
        venue_pct = after.exposure(venue) / sim.equity * _HUNDRED
        if venue_pct > limits.max_venue_exposure_pct:
            return _block("max_venue_exposure_pct", f"venue '{venue}' exposure would be {_fmt2(venue_pct)}% of "
                                                    f"equity after fill (cap {_fmt2(limits.max_venue_exposure_pct)}%)")
        fc_after = sim.free_collateral - wn / order.leverage
        reserve = sim.equity * limits.cash_buffer_pct / _HUNDRED
        if fc_after < reserve:
            return _block("cash_buffer", f"free collateral after fill {_fmt(fc_after)} below reserve "
                                         f"{_fmt(reserve)} ({_fmt2(limits.cash_buffer_pct)}% of equity)")
        acct_lev = after.exposure() / sim.equity
        if acct_lev > limits.max_account_leverage:
            return _block("max_leverage", f"account leverage after fill {_fmt(acct_lev, 4)} exceeds "
                                          f"max_account_leverage {_fmt(limits.max_account_leverage)}")

    # PASS: apply to the simulation at worst plausible price.
    sim.positions[key] = new
    sim.prices[key] = valuation
    if increasing:
        sim.free_collateral -= wn / order.leverage
    sim.counts[order.strategy_id] = s_count + 1
    sim.global_count += 1
    sim.batch_fps[fp] = order.id
    return None


def _mark_price(ctx: AccountContext, key: str) -> Decimal | None:
    m = ctx.marks.get(key)
    return m.price if m else ctx.position_prices.get(key)


def _is_today(ctx: AccountContext, now: datetime) -> bool:
    return ctx.daily_date is None or ctx.daily_date == now.astimezone(timezone.utc).date()


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #


def evaluate(orders: Iterable[Order], context: Any, limits: Any, *, now: datetime | None = None) -> list[Verdict]:
    """Evaluate ``orders`` in sequence. ``context`` and ``limits`` may be parsed
    objects, raw JSON-shaped dicts, ``None``, or an exception from loading;
    anything unusable blocks every order (fail closed)."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    orders = list(orders)

    def all_blocked(rule_id: str, detail: str) -> list[Verdict]:
        return [Verdict(_oid(o), try_fingerprint(o), BLOCK, rule_id, f"BLOCK {rule_id}: {detail}", now)
                for o in orders]

    with localcontext(_CALC):
        try:
            lim = _coerce_limits(limits)
        except LimitsError as e:
            return all_blocked("limits_unavailable", str(e))
        try:
            ctx = _coerce_context(context)
        except ContextError as e:
            return all_blocked("context_unavailable", str(e))

        today = _is_today(ctx, now)
        sim = _Sim(
            equity=ctx.equity,
            free_collateral=ctx.free_collateral,
            positions=dict(ctx.positions),
            prices={**ctx.position_prices},
            counts=dict(ctx.order_counts) if today else {},
            global_count=ctx.global_count if today else 0,
            batch_fps={},
        )
        verdicts = []
        seen_ids: set[str] = set()
        for o in orders:
            fp = try_fingerprint(o)
            oid = _oid(o)
            if oid in seen_ids:
                result = _block("malformed", f"id: duplicate order id '{oid}' in batch")
            else:
                result = _evaluate_one(o, fp, sim, ctx, lim, now)
            seen_ids.add(oid)
            if result is None:
                verdicts.append(Verdict(o.id, fp, PASS, None, f"PASS: {len(PER_ORDER_RULES)} rules passed", now))
            else:
                rule_id, message = result
                verdicts.append(Verdict(_oid(o), fp, BLOCK, rule_id, message, now))
        return verdicts


def _oid(o: Any) -> str:
    oid = getattr(o, "id", "")
    return oid if isinstance(oid, str) else repr(oid)


def _coerce_limits(limits: Any) -> Limits:
    if isinstance(limits, Limits):
        return limits
    if isinstance(limits, LimitsError):
        raise limits
    if limits is None:
        raise LimitsError("no limits supplied")
    if isinstance(limits, BaseException):
        raise LimitsError(f"limits failed to load: {limits}")
    return parse_limits(limits)


def _coerce_context(context: Any) -> AccountContext:
    if isinstance(context, ContextError):
        raise context
    if context is None:
        raise ContextError("no context supplied")
    if isinstance(context, BaseException):
        raise ContextError(f"context failed to load: {context}")
    return parse_context(context)
