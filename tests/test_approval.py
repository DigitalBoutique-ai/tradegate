"""Phase 3 Mode A: parse_approval. Every rejection branch tested separately."""

from __future__ import annotations

import pytest

from tradegate.core.authz import BATCH_WORDS, HEDGE_WORDS, parse_approval, symbol_aliases
from tests.helpers import make_order

ORDER = make_order()  # BTC-PERP buy 0.01 @ 60000, notional 600
BATCH = ["BTC-PERP", "ETH-PERP"]


def ok(reply, order=ORDER, batch=BATCH):
    return parse_approval(reply, order, batch)


# --- acceptance --------------------------------------------------------------- #

@pytest.mark.parametrize("reply", [
    "yes", "y", "Yes", "YES", "yes.", "y!", "yes BTC", "yes btc-perp", "yes BTC-PERP 0.01",
    "yes 600", "yes $60,000", "yes 0.010", "yes, 0.01 BTC at 60000", "yes  please",
])
def test_exact_match_acceptance(reply):
    assert ok(reply) == (True, "approved")


# --- branch 1: empty ---------------------------------------------------------- #

@pytest.mark.parametrize("reply", ["", "   ", "\n\t", None], ids=["empty", "spaces", "whitespace", "none"])
def test_reject_empty(reply):
    accepted, reason = ok(reply)
    assert not accepted and reason.startswith("empty reply")


# --- branch 2: first word ------------------------------------------------------ #

@pytest.mark.parametrize("reply", ["ok", "sure", "go", "do it", "send it", "ship it", "\U0001F44D", "yeah",
                                   "yep", "affirmative", "approve", "no", "yesss", "y'all"])
def test_reject_first_word_not_yes(reply):
    accepted, reason = ok(reply)
    assert not accepted and reason.startswith("reply must start with 'yes' or 'y'")


# --- branch 3: batch words ---------------------------------------------------- #

@pytest.mark.parametrize("word", sorted(BATCH_WORDS))
def test_reject_batch_word(word):
    accepted, reason = ok(f"yes {word}")
    assert not accepted and reason.startswith(f"reply contains batch word '{word}'")


def test_reject_batch_word_mid_sentence():
    accepted, reason = ok("y, send them")
    assert not accepted and "batch word 'them'" in reason


# --- branch 4: hedges / negations -------------------------------------------- #

@pytest.mark.parametrize("word", sorted(HEDGE_WORDS))
def test_reject_hedge_word(word):
    accepted, reason = ok(f"yes {word}")
    assert not accepted and reason.startswith(f"reply contains '{word}' after the yes")


def test_reject_conditional_yes_with_curly_apostrophe():
    accepted, reason = ok("yes, don’t wait")
    assert not accepted and "'don't'" in reason


def test_reject_yes_but_smaller():
    accepted, reason = ok("yes but smaller")
    assert not accepted and "'but'" in reason


# --- branch 5: tickers ------------------------------------------------------- #

def test_reject_other_batch_symbol():
    accepted, reason = ok("yes ETH")
    assert not accepted and reason.startswith("reply names ETH-PERP from the batch; this order is BTC-PERP")


def test_reject_both_symbols_named():
    accepted, reason = ok("yes btc eth-perp")
    assert not accepted and "ETH-PERP" in reason


def test_reject_unknown_ticker():
    accepted, reason = ok("yes SOL")
    assert not accepted and reason == "reply names 'SOL', which is not this order's symbol BTC-PERP"


def test_reject_ambiguous_base_across_batch_then_full_symbol_accepted():
    batch = ["BTC-PERP", "BTC-USD"]
    accepted, reason = ok("yes btc", batch=batch)
    assert not accepted and "BTC-USD" in reason
    assert ok("yes BTC-PERP", batch=batch) == (True, "approved")


# --- branch 6: numbers ------------------------------------------------------- #

def test_reject_wrong_size():
    accepted, reason = ok("yes 0.1")
    assert not accepted and reason == ("number 0.1 does not match this order "
                                       "(quantity 0.01, notional 600, limit price 60000)")


def test_reject_one_right_one_wrong_number():
    accepted, reason = ok("yes 0.01 at 59000")
    assert not accepted and reason.startswith("number 59000 does not match")


@pytest.mark.parametrize("reply", ["yes 5k", "yes 3x"], ids=["k-suffix", "leverage"])
def test_reject_numbers_with_suffix(reply):
    assert not ok(reply)[0]


def test_reject_ambiguous_comma_number():
    accepted, reason = ok("yes 0,01")
    assert not accepted and reason.startswith("number '0,01' is ambiguous")


def test_number_in_symbol_is_not_an_amount():
    order = make_order(symbol="1000PEPE-PERP", quantity="x")  # amounts irrelevant: only symbol digits present
    assert parse_approval("yes 1000PEPE-PERP", order, ["1000PEPE-PERP"]) == (True, "approved")


def test_market_order_amounts_have_no_limit_price():
    m = make_order(order_type="market", limit_price=None)
    accepted, reason = parse_approval("yes 7", m, BATCH)
    assert not accepted and "limit price" not in reason


# --- aliases ----------------------------------------------------------------- #

def test_symbol_aliases():
    assert symbol_aliases("BTC-PERP") == {"btc-perp", "btc"}
    assert symbol_aliases("SOLUSDT") == {"solusdt", "sol"}
    assert symbol_aliases("ETH/USD") == {"eth/usd", "eth"}
