"""Phase 2: every rule has at least one PASS and one BLOCK test."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
from decimal import getcontext, localcontext

import pytest

from tradegate.core.limits import LimitsError
from tradegate.core.rules import BLOCK, PASS, PER_ORDER_RULES, ContextError, Verdict, evaluate
from tests.helpers import T0, at, make_context, make_limits, make_order


def run(orders, ctx=None, limits=None, now=T0):
    return evaluate(orders, make_context() if ctx is None else ctx, make_limits() if limits is None else limits, now=now)


def one(order, **kw) -> Verdict:
    (v,) = run([order], **kw)
    return v


def assert_pass(v: Verdict):
    assert v.verdict == PASS, v.message
    assert v.rule_id is None
    assert v.message == f"PASS: {len(PER_ORDER_RULES)} rules passed"


def assert_block(v: Verdict, rule_id: str, message: str | None = None):
    assert v.verdict == BLOCK, f"expected BLOCK {rule_id}, got PASS"
    assert v.rule_id == rule_id, v.message
    assert v.message.startswith(f"BLOCK {rule_id}: ")
    if message is not None:
        assert v.message == message


BTC_LONG = lambda q: [{"venue": "hyperliquid", "symbol": "BTC-PERP", "quantity": q, "mark_price": "60000"}]


def test_baseline_passes_with_full_verdict_shape():
    v = one(make_order())
    assert_pass(v)
    assert v.order_id == "o1" and len(v.fingerprint) == 64 and v.evaluated_at == T0
    assert Verdict.from_dict(v.to_dict()) == v


# --- malformed --------------------------------------------------------------- #

@pytest.mark.parametrize(
    "order,message",
    [
        (make_order(quantity=D("-1")), "BLOCK malformed: quantity: must be > 0"),
        (make_order(order_type="limit", limit_price=None), "BLOCK malformed: limit_price: limit order requires limit_price"),
        (make_order(venue="kraken"), "BLOCK malformed: venue: unknown venue 'kraken'"),
        (make_order(notional=600.0), "BLOCK malformed: notional: must be Decimal, got float"),
        (make_order(notional=D("650")), "BLOCK malformed: notional: notional 650 != quantity × limit_price 600 beyond 1 bps"),
        (make_order(side="sell", reduce_only=True), "BLOCK malformed: reduce_only: reduce_only order would increase position"),
    ],
    ids=["negative-qty", "limit-no-price", "unknown-venue", "float-notional", "notional-mismatch", "reduce-only-no-position"],
)
def test_malformed_blocks(order, message):
    assert_block(one(order), "malformed", message)


def test_malformed_unfingerprintable_has_none_fingerprint():
    v = one(make_order(quantity=0.01))
    assert v.fingerprint is None


def test_malformed_reduce_only_larger_than_position():
    assert_block(one(make_order(side="sell", reduce_only=True, quantity=D("0.02"), notional=D("1200")),
                     ctx=make_context(positions=BTC_LONG("0.01"))), "malformed")


def test_malformed_pass_reduce_only_that_reduces():
    assert_pass(one(make_order(side="sell", reduce_only=True), ctx=make_context(positions=BTC_LONG("0.01"))))


def test_malformed_pass_notional_within_tolerance():
    assert_pass(one(make_order(notional=D("600.05"))))  # 0.83 bps


# --- denylist ---------------------------------------------------------------- #

def test_denylist_blocks_venue_case_insensitive():
    lim = make_limits(denylist={"venues": ["HyperLiquid"], "symbols": []})
    assert_block(one(make_order(), limits=lim), "denylist", "BLOCK denylist: venue 'hyperliquid' is on the denylist")


def test_denylist_blocks_symbol():
    lim = make_limits(denylist={"venues": [], "symbols": ["btc-perp"]})
    assert_block(one(make_order(symbol=" btc-perp"), limits=lim), "denylist",
                 "BLOCK denylist: symbol 'BTC-PERP' is on the denylist")


def test_denylist_pass_other_symbol():
    lim = make_limits(denylist={"venues": ["binance"], "symbols": ["DOGE-PERP"]})
    assert_pass(one(make_order(), limits=lim))


# --- duplicate --------------------------------------------------------------- #

def test_duplicate_blocks_recent_fingerprint():
    fp = one(make_order()).fingerprint
    ctx = make_context(recent=[{"fingerprint": fp, "status": "placed", "at": at(-120).isoformat()}])
    assert_block(one(make_order(id="o2"), ctx=ctx), "duplicate",
                 f"BLOCK duplicate: fingerprint {fp[:12]} already placed at {at(-120).isoformat()} (window 300s)")


def test_duplicate_pass_outside_window():
    fp = one(make_order()).fingerprint
    ctx = make_context(recent=[{"fingerprint": fp, "status": "placed", "at": at(-301).isoformat()}])
    assert_pass(one(make_order(id="o2"), ctx=ctx))


def test_duplicate_blocks_within_batch():
    v1, v2 = run([make_order(id="a"), make_order(id="b", quantity=D("0.010"), notional=D("600.0"))])
    assert_pass(v1)
    assert_block(v2, "duplicate", f"BLOCK duplicate: fingerprint {v1.fingerprint[:12]} already passed earlier in this batch as order 'a'")


# --- leverage_requires_opt_in ------------------------------------------------- #

def test_leverage_requires_opt_in_blocks():
    assert_block(one(make_order(leverage=D("2"))), "leverage_requires_opt_in",
                 "BLOCK leverage_requires_opt_in: leverage 2 > 1 and leverage_enabled is false")


def test_leverage_requires_opt_in_pass_when_enabled():
    assert_pass(one(make_order(leverage=D("2")), limits=make_limits(leverage_enabled=True)))


# --- max_leverage ------------------------------------------------------------ #

def test_max_leverage_blocks_order_leverage():
    assert_block(one(make_order(leverage=D("4")), limits=make_limits(leverage_enabled=True)), "max_leverage",
                 "BLOCK max_leverage: order leverage 4 exceeds max_order_leverage 3")


def _acct_lev_setup():
    lim = make_limits(leverage_enabled=True, max_position_pct="100", max_venue_exposure_pct="100")
    ctx = make_context(positions=[{"venue": "binance", "symbol": "ETHUSDT", "quantity": "6", "mark_price": "3000"}])
    return lim, ctx


def test_max_leverage_blocks_account_leverage_after_fill():
    lim, ctx = _acct_lev_setup()
    o = make_order(quantity=D("0.05"), notional=D("3000"), leverage=D("3"))
    assert_block(one(o, ctx=ctx, limits=lim), "max_leverage",
                 "BLOCK max_leverage: account leverage after fill 2.1 exceeds max_account_leverage 2")


def test_max_leverage_pass():
    lim, ctx = _acct_lev_setup()
    assert_pass(one(make_order(leverage=D("3")), ctx=ctx, limits=lim))


# --- min / max order notional ----------------------------------------------- #

def test_min_order_notional_blocks():
    assert_block(one(make_order(quantity=D("0.0001"), notional=D("6"))), "min_order_notional",
                 "BLOCK min_order_notional: notional 6 below floor 10")


def test_min_order_notional_pass_at_floor():
    assert_pass(one(make_order(quantity=D("0.0001"), limit_price=D("100000"), notional=D("10"),
                               symbol="BTC-PERP")))


def test_max_order_notional_blocks():
    assert_block(one(make_order(quantity=D("0.1"), notional=D("6000"))), "max_order_notional",
                 "BLOCK max_order_notional: notional 6000 exceeds ceiling 5000")


def test_max_order_notional_uses_worst_plausible_price():
    # declared 4990 is under the ceiling; worst price 60000 * 1.005 = 60300 -> 0.0832 * 60300 = 5016.96
    o = make_order(order_type="market", limit_price=None, quantity=D("0.0832"), notional=D("4992"))
    assert_block(one(o), "max_order_notional", "BLOCK max_order_notional: notional 5016.96 exceeds ceiling 5000")


def test_max_order_notional_pass_at_ceiling():
    lim = make_limits(max_position_pct="100", max_venue_exposure_pct="100")
    assert_pass(one(make_order(quantity=D("0.08"), limit_price=D("62500"), notional=D("5000")), limits=lim,
                    ctx=make_context(marks={})))


# --- slippage_band ----------------------------------------------------------- #

def mkt(**kw):
    base = dict(order_type="market", limit_price=None)
    base.update(kw)
    return make_order(**base)


def test_slippage_band_pass_at_mark():
    assert_pass(one(mkt()))


def test_slippage_band_blocks_far_reference():
    assert_block(one(mkt(notional=D("610"))), "slippage_band",
                 "BLOCK slippage_band: reference price 61000 is 166.67 bps from mark 60000 (band 50 bps)")


def test_slippage_band_blocks_missing_mark():
    assert_block(one(mkt(symbol="DOGE-PERP")), "slippage_band", "BLOCK slippage_band: no mark for hyperliquid:DOGE-PERP")


def test_slippage_band_blocks_stale_mark():
    assert_block(one(mkt(), now=at(31)), "slippage_band",
                 "BLOCK slippage_band: mark for hyperliquid:BTC-PERP is 31s old (max 30s)")


def test_slippage_band_pass_mark_exactly_at_max_age():
    assert_pass(one(mkt(), now=at(30)))


def test_slippage_band_not_applied_to_limit_orders():
    assert_pass(one(make_order(symbol="DOGE-PERP")))  # no mark needed for a limit order


# --- daily_order_count ------------------------------------------------------- #

def test_daily_order_count_blocks_strategy():
    ctx = make_context(daily={"date": "2026-12-08", "order_counts": {"strat-a": 20}, "global_count": 20, "realized_pnl": "0"})
    assert_block(one(make_order(), ctx=ctx), "daily_order_count",
                 "BLOCK daily_order_count: strategy 'strat-a' at 20 orders today (limit 20)")


def test_daily_order_count_blocks_global():
    ctx = make_context(daily={"date": "2026-12-08", "order_counts": {}, "global_count": 100, "realized_pnl": "0"})
    assert_block(one(make_order(), ctx=ctx), "daily_order_count",
                 "BLOCK daily_order_count: global at 100 orders today (limit 100)")


def test_daily_order_count_pass_below_limit():
    ctx = make_context(daily={"date": "2026-12-08", "order_counts": {"strat-a": 19}, "global_count": 99, "realized_pnl": "0"})
    assert_pass(one(make_order(), ctx=ctx))


def test_daily_order_count_counts_within_batch():
    ctx = make_context(daily={"date": "2026-12-08", "order_counts": {"strat-a": 19}, "global_count": 19, "realized_pnl": "0"})
    v1, v2 = run([make_order(id="a"), make_order(id="b", symbol="ETH-PERP", quantity=D("0.2"), limit_price=D("3000"))], ctx=ctx)
    assert_pass(v1)
    assert_block(v2, "daily_order_count")


def test_daily_counts_from_previous_day_are_ignored():
    ctx = make_context(daily={"date": "2026-12-07", "order_counts": {"strat-a": 50}, "global_count": 500, "realized_pnl": "-9999"})
    assert_pass(one(make_order(), ctx=ctx))


# --- daily_realized_loss ----------------------------------------------------- #

def _loss_ctx(pnl, **kw):
    return make_context(daily={"date": "2026-12-08", "order_counts": {}, "global_count": 0, "realized_pnl": pnl}, **kw)


def test_daily_realized_loss_blocks_at_limit():
    assert_block(one(make_order(), ctx=_loss_ctx("-500")), "daily_realized_loss",
                 "BLOCK daily_realized_loss: realized loss 500 has reached limit 500; only reduce_only orders permitted")


def test_daily_realized_loss_pass_just_under():
    assert_pass(one(make_order(), ctx=_loss_ctx("-499.99")))


def test_daily_realized_loss_permits_reduce_only():
    o = make_order(side="sell", reduce_only=True)
    assert_pass(one(o, ctx=_loss_ctx("-800", positions=BTC_LONG("0.01"))))


# --- max_position_pct -------------------------------------------------------- #

def test_max_position_pct_blocks():
    assert_block(one(make_order(), ctx=make_context(positions=BTC_LONG("0.04"))), "max_position_pct",
                 "BLOCK max_position_pct: hyperliquid:BTC-PERP would be 30.00% of equity after fill (cap 25.00%)")


def test_max_position_pct_pass():
    assert_pass(one(make_order(), ctx=make_context(positions=BTC_LONG("0.03"))))


def test_max_position_pct_permits_reducing_an_over_cap_position():
    assert_pass(one(make_order(side="sell"), ctx=make_context(positions=BTC_LONG("0.05"))))


def test_short_position_increase_is_risk_increasing():
    ctx = make_context(positions=BTC_LONG("-0.04"))
    assert_block(one(make_order(side="sell"), ctx=ctx), "max_position_pct")


# --- max_venue_exposure_pct -------------------------------------------------- #

ETH_EXPOSURE = [{"venue": "hyperliquid", "symbol": "ETH-PERP", "quantity": "1.8", "mark_price": "3000"}]


def test_max_venue_exposure_pct_pass_at_cap():
    assert_pass(one(make_order(), ctx=make_context(positions=ETH_EXPOSURE)))  # 5400 + 600 = 60.00%


def test_max_venue_exposure_pct_blocks():
    o = make_order(quantity=D("0.011"), notional=D("660"))
    assert_block(one(o, ctx=make_context(positions=ETH_EXPOSURE)), "max_venue_exposure_pct",
                 "BLOCK max_venue_exposure_pct: venue 'hyperliquid' exposure would be 60.60% of equity after fill (cap 60.00%)")


def test_venue_exposure_ignores_other_venues():
    pos = [{"venue": "binance", "symbol": "SOLUSDT", "quantity": "40", "mark_price": "150"}]  # 6000 on binance
    assert_pass(one(make_order(), ctx=make_context(positions=pos)))


# --- cash_buffer ------------------------------------------------------------- #

def test_cash_buffer_blocks():
    assert_block(one(make_order(), ctx=make_context(free_collateral="2500")), "cash_buffer",
                 "BLOCK cash_buffer: free collateral after fill 1900 below reserve 2000 (20.00% of equity)")


def test_cash_buffer_pass_exactly_at_reserve():
    assert_pass(one(make_order(), ctx=make_context(free_collateral="2600")))


def test_cash_buffer_uses_leverage_for_margin():
    lim = make_limits(leverage_enabled=True)
    assert_pass(one(make_order(leverage=D("3")), ctx=make_context(free_collateral="2200"), limits=lim))


# --- aggregate batch: individually fine, collectively over the cap ------------ #

def test_batch_aggregate_breach_caught_on_third_order():
    o1 = make_order(id="o1", quantity=D("0.014"), notional=D("840"))
    o2 = make_order(id="o2", quantity=D("0.015"), notional=D("900"))
    o3 = make_order(id="o3", quantity=D("0.016"), notional=D("960"))
    for o in (o1, o2, o3):
        assert_pass(one(o))  # each is fine on its own
    v1, v2, v3 = run([o1, o2, o3])
    assert_pass(v1)
    assert_pass(v2)
    assert_block(v3, "max_position_pct",
                 "BLOCK max_position_pct: hyperliquid:BTC-PERP would be 27.00% of equity after fill (cap 25.00%)")


def test_blocked_order_is_not_applied_to_simulation():
    big = make_order(id="big", quantity=D("0.05"), notional=D("3000"))  # 30% -> blocked
    small = make_order(id="small", quantity=D("0.02"), notional=D("1200"))  # 20% -> fine if big not applied
    vb, vs = run([big, small])
    assert_block(vb, "max_position_pct")
    assert_pass(vs)


def test_batch_cash_buffer_aggregate():
    ctx = make_context(free_collateral="3300")
    a = make_order(id="a", quantity=D("0.01"), notional=D("600"))
    b = make_order(id="b", symbol="ETH-PERP", quantity=D("0.25"), limit_price=D("3000"), notional=D("750"))
    va, vb = run([a, b], ctx=ctx)
    assert_pass(va)
    assert_block(vb, "cash_buffer")


def test_verdicts_returned_in_submitted_order():
    orders = [make_order(id=f"x{i}", quantity=D(f"0.00{i}"), notional=D(f"{60 * i}")) for i in range(1, 4)]
    assert [v.order_id for v in run(orders)] == ["x1", "x2", "x3"]


# --- fail closed --------------------------------------------------------------- #

@pytest.mark.parametrize(
    "limits,detail",
    [
        (None, "no limits supplied"),
        ({}, "limits missing required key(s)"),
        (LimitsError("limits file is empty"), "limits file is empty"),
        (OSError("disk gone"), "limits failed to load: disk gone"),
        ("not a dict", "limits must be an object"),
    ],
    ids=["none", "empty-dict", "limits-error", "other-exception", "wrong-type"],
)
def test_limits_unavailable_blocks_every_order(limits, detail):
    vs = evaluate([make_order(id="a"), make_order(id="b", side="sell")], make_context(), limits, now=T0)
    assert len(vs) == 2
    for v in vs:
        assert_block(v, "limits_unavailable")
        assert detail in v.message


def test_partially_specified_limits_block():
    lim = make_limits()
    del lim["cash_buffer_pct"]
    assert_block(one(make_order(), limits=lim), "limits_unavailable",
                 "BLOCK limits_unavailable: limits missing required key(s): cash_buffer_pct")


@pytest.mark.parametrize(
    "ctx,detail",
    [
        (None, "no context supplied"),
        (ContextError("bad"), "bad"),
        (ValueError("nope"), "context failed to load: nope"),
        ({"equity": "0", "free_collateral": "1"}, "context.equity must be > 0"),
        ({"free_collateral": "1"}, "context missing required key: equity"),
    ],
    ids=["none", "context-error", "other-exception", "zero-equity", "missing-equity"],
)
def test_context_unavailable_blocks_every_order(ctx, detail):
    vs = evaluate([make_order()], ctx, make_limits(), now=T0)
    assert_block(vs[0], "context_unavailable")
    assert detail in vs[0].message


def test_naive_now_rejected():
    with pytest.raises(ValueError):
        evaluate([make_order()], make_context(), make_limits(), now=T0.replace(tzinfo=None))


def test_default_now_is_used():
    (v,) = evaluate([make_order(order_type="limit")], make_context(), make_limits())
    assert v.evaluated_at.tzinfo is not None


def test_independent_of_caller_decimal_context():
    with localcontext() as c:
        c.prec = 3
        assert_block(one(make_order(), ctx=make_context(positions=BTC_LONG("0.04"))), "max_position_pct")
        assert_pass(one(make_order(notional=D("600.05"))))
    assert getcontext().prec == 28
