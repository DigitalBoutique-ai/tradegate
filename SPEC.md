# tradegate — SPEC (v1)

Status: Phase 0 spec, written before code. Source: `BUILD_PROMPT.md`.
Where this spec decides something that `BUILD_PROMPT.md` leaves open, it says
so in §7 "Decisions not covered by the build prompt".

tradegate decides whether an order may be placed, binds that decision to the
exact order by fingerprint, records the authorization, and emits a ticket that
an adapter can execute. It **never places orders and never handles
credentials**. It has no exchange client, no signer, and no secret storage.

---

## 1. `Order` schema

`tradegate.core.orders.Order` is a `@dataclass(frozen=True)`. Building an
`Order` does not validate it. A malformed order must still come out of
`evaluate()` as a BLOCK verdict carrying its id. Validation is the job of the
`malformed` rule.

| # | Field | Type | Fingerprinted | Notes |
|---|---|---|---|---|
| 1 | `id` | `str` | no | Caller-assigned and unique within a batch. Excluded so a re-proposed order with a new id is still recognised as the same economic order. |
| 2 | `venue` | `str` | **yes** | Canonical form: whitespace stripped, lowercased. Must appear in `limits.venues`. |
| 3 | `symbol` | `str` | **yes** | Canonical form: whitespace stripped, uppercased. |
| 4 | `side` | `str`: `"buy"` \| `"sell"` | **yes** | Exact lowercase literal. |
| 5 | `order_type` | `str`: `"market"` \| `"limit"` | **yes** | Exact lowercase literal. |
| 6 | `quantity` | `Decimal` | **yes** | Must be finite and > 0, with at most 18 decimal places. |
| 7 | `notional` | `Decimal` | **yes** | Quote-currency value the strategy claims for the order. Finite, > 0, at most 18 dp. |
| 8 | `limit_price` | `Decimal \| None` | **yes** | Required (finite, > 0) for `limit` orders. Must be `None` for `market` orders. |
| 9 | `leverage` | `Decimal`, default `Decimal("1")` | **yes** | Must be ≥ 1. |
| 10 | `reduce_only` | `bool` | **yes** | Must be a real `bool`, not a truthy value. |
| 11 | `time_in_force` | `str`: `"gtc"` \| `"ioc"` \| `"fok"` | **yes** | Exact lowercase literal. Fingerprinted by the Phase 1 correction (2026-12-08), because moving from `gtc` to `ioc` after authorization changes how the order executes. See FM-10. |
| 12 | `strategy_id` | `str` | no | Non-empty. Bound to the authorization by order id, not by fingerprint (FM-10). |
| 13 | `proposed_at` | `datetime` (timezone-aware) | no | Converted to UTC. A naive datetime is malformed. |
| 14 | `metadata` | `dict` | no | Opaque to tradegate. Excluded from equality and hashing. |

**Numeric discipline.** Every money and quantity field is `decimal.Decimal`. A
`float`, `int` or `str` in a Decimal field is malformed when it reaches
`evaluate()`, and `fingerprint()` raises `FingerprintError` on it. When orders
are loaded from JSON, Decimal fields must be JSON **strings** such as
`"1.50"`. A JSON number in a Decimal field is malformed. The loader parses with
`parse_float=Decimal`, so no float object exists even transiently.

### 1.1 Fingerprint

`fingerprint(order) -> str` returns the lowercase SHA-256 hex digest of this
UTF-8 canonical serialization:

```
tradegate-fp-v1\n
venue:<len>:<value>\n
symbol:<len>:<value>\n
side:<len>:<value>\n
order_type:<len>:<value>\n
quantity:<len>:<value>\n
notional:<len>:<value>\n
limit_price:<len>:<value>\n
leverage:<len>:<value>\n
reduce_only:<len>:<value>\n
time_in_force:<len>:<value>\n
```

- **Field order** is fixed by the code above. It never comes from dict
  iteration or JSON key order. `<len>` is the length of `<value>` in
  characters, so a value can never smuggle in a field boundary.
- **Strings** are canonicalised as described in §1. `venue` is
  stripped and lowercased, and `symbol` is stripped and uppercased.
- **Decimals** are written in plain notation at a fixed exponent of 18
  decimal places: `Decimal("1.5")` and `Decimal("1.50")` both become
  `1.500000000000000000`. Negative zero becomes `0.000000000000000000`.
  Quantizing runs in a local `decimal.Context(prec=80)` that traps
  `Inexact`. A value with more than 18 decimal places raises
  `FingerprintError` and is not rounded, because rounding would let two
  distinct orders collide. NaN and Infinity also raise.
- `limit_price=None` is written as the literal `null`. It cannot collide with
  a Decimal, because Decimals always contain a `.`.
- `reduce_only` is written as `true` or `false`.
- `time_in_force` is written as its exact literal (`gtc`, `ioc` or `fok`), the same way `side` and `order_type` are.
- The fingerprint format stays `tradegate-fp-v1`. No v1 fingerprint was ever persisted before `time_in_force` was added, so no version bump is needed.
- Locale plays no part: Python's `format(d, "f")` ignores locale.

---

## 2. Rules (Phase 2)

`evaluate(orders, context, limits, *, now) -> list[Verdict]`

`Verdict = (order_id, fingerprint, verdict, rule_id, message, evaluated_at)`.
`verdict` is `"PASS"` or `"BLOCK"`. A PASS verdict has `rule_id=None` and the
message `PASS: <n> rules passed`. `fingerprint` is `None` only when the order is
too malformed to fingerprint.

**Sequencing.** Orders are evaluated in submitted order against a *simulated*
copy of the context. Each PASS order is applied to the simulated copy as if it
had filled at its **worst plausible price** before the next order is evaluated.
BLOCKed orders are not applied. A BLOCK is terminal: the order never reaches
authorization or an adapter. Within one order, rules run in the table order
below and the **first** BLOCK wins.

**Worst plausible price (`wp`):**
- market: `mark × (1 + slippage_band_bps / 10000)`, whatever the side, since a
  higher price means more exposure.
- limit: `max(limit_price, mark)` when a mark exists, otherwise `limit_price`.

**Worst notional:** `wn = quantity × wp`.

**Risk-increasing:** an order is risk-increasing when it increases `|net
position|` on its `(venue, symbol)` key. The four exposure rules (marked †)
block only risk-increasing orders, so an order that cuts an over-limit
position always gets through.

### 2.1 Batch-level, fail-closed pre-checks

| rule_id | Inputs | BLOCK message format |
|---|---|---|
| `limits_unavailable` | the limits source | `BLOCK limits_unavailable: <detail>` |
| `context_unavailable` | the context source | `BLOCK context_unavailable: <detail>` |

If either pre-check fails, **every** order in the batch gets this BLOCK. No
default-permissive path exists. The limits file is unavailable when it is
missing, empty, unparseable, missing any required key, carrying any unknown
key, or holding any value of the wrong type or out of range (§2.3).

### 2.2 Per-order rules, in evaluation order

| # | rule_id | Inputs | BLOCK message format(s) |
|---|---|---|---|
| 1 | `malformed` | order fields; `limits.venues`; `limits.limit_price_tolerance_bps`; simulated position (for reduce_only) | `BLOCK malformed: <field>: <problem>`. Problems include: `must be Decimal, got <type>`, `must be > 0`, `must be finite`, `more than 18 decimal places`, `limit order requires limit_price`, `market order must not have limit_price`, `unknown venue '<v>'`, `must be one of <set>`, `must be timezone-aware`, `notional <n> != quantity × limit_price <q×p> beyond <t> bps`, `reduce_only order would increase position`, `duplicate order id '<id>' in batch` (the second and later occurrences). |
| 2 | `denylist` | `venue`, `symbol`; `limits.denylist.{venues,symbols}` | `BLOCK denylist: venue '<venue>' is on the denylist` · `BLOCK denylist: symbol '<SYMBOL>' is on the denylist` |
| 3 | `duplicate` | fingerprint; `context.recent` (fingerprints authorized or placed, with timestamps); earlier PASS orders in this batch; `limits.dedupe_window_s` | `BLOCK duplicate: fingerprint <fp[:12]> already <status> at <iso_ts> (window <w>s)` · `BLOCK duplicate: fingerprint <fp[:12]> already passed earlier in this batch as order '<id>'` |
| 4 | `leverage_requires_opt_in` | `leverage`; `limits.leverage_enabled` | `BLOCK leverage_requires_opt_in: leverage <lev> > 1 and leverage_enabled is false` |
| 5 | `max_leverage` (per-order part) | `leverage`; `limits.max_order_leverage` | `BLOCK max_leverage: order leverage <lev> exceeds max_order_leverage <cap>` |
| 6 | `min_order_notional` | `notional`; `limits.min_order_notional` | `BLOCK min_order_notional: notional <n> below floor <floor>` |
| 7 | `max_order_notional` | `max(notional, wn)`; `limits.max_order_notional` | `BLOCK max_order_notional: notional <n> exceeds ceiling <cap>` |
| 8 | `slippage_band` (market orders only) | `notional / quantity` (the reference price); `context.marks[venue:symbol]`; `limits.slippage_band_bps`; `limits.max_mark_age_s`; `now` | `BLOCK slippage_band: no mark for <venue>:<SYMBOL>` · `BLOCK slippage_band: mark for <venue>:<SYMBOL> is <age>s old (max <max>s)` · `BLOCK slippage_band: reference price <ref> is <bps> bps from mark <mark> (band <band> bps)` |
| 9 | `daily_order_count` | `strategy_id`; `context.daily.order_counts`, raised to at least the store's own count of tickets emitted today; PASS orders earlier in the batch; `limits.daily_order_count.{per_strategy,global}` | `BLOCK daily_order_count: strategy '<s>' at <n> orders today (limit <cap>)` · `BLOCK daily_order_count: global at <n> orders today (limit <cap>)` |
| 10 | `daily_realized_loss` | `context.daily.realized_pnl` (negative means loss); `reduce_only`; `limits.daily_realized_loss` | `BLOCK daily_realized_loss: realized loss <loss> has reached limit <limit>; only reduce_only orders permitted` |
| 11 | `max_position_pct` † | simulated position after the fill, valued at `max(mark, wp)`; simulated equity; `limits.max_position_pct` | `BLOCK max_position_pct: <venue>:<SYMBOL> would be <pct>% of equity after fill (cap <cap>%)` |
| 12 | `max_venue_exposure_pct` † | gross simulated exposure on the venue after the fill; equity; `limits.max_venue_exposure_pct` | `BLOCK max_venue_exposure_pct: venue '<venue>' exposure would be <pct>% of equity after fill (cap <cap>%)` |
| 13 | `cash_buffer` † | `free_collateral − wn / leverage` after the fill; equity; `limits.cash_buffer_pct` | `BLOCK cash_buffer: free collateral after fill <fc> below reserve <reserve> (<pct>% of equity)` |
| 14 | `max_leverage` (account part) † | gross simulated exposure across all venues ÷ equity after the fill; `limits.max_account_leverage` | `BLOCK max_leverage: account leverage after fill <x> exceeds max_account_leverage <cap>` |

**Formatting:** percentages and basis points use 2 decimal places, ages are
whole seconds, and amounts are Decimal strings in plain notation.

**Thresholds:**
- `daily_realized_loss` blocks when `loss ≥ limit`: reaching the limit
  counts as breaching it.
- `slippage_band` blocks when `bps > band`.
- A mark is stale when `age > max_mark_age_s`.
- The percentage caps block when `pct > cap`.
- `cash_buffer` blocks when `fc < reserve`.
- `max_order_notional` blocks when `n > cap`.
- `min_order_notional` blocks when `n < floor`.

`reduce_only` orders are exempt from `daily_realized_loss` and from the †
rules. They are still subject to `malformed`, which blocks a reduce_only order
that would actually increase the position, so the exemption cannot be abused.
Every other rule applies to them as well, `daily_order_count` included.

### 2.3 `limits.json`

All keys are required and unknown keys are rejected. Decimals are JSON
strings. Counts and seconds are JSON integers greater than 0. Percentage
values are **percent** in (0, 100], so `"25"` means 25%. If someone writes
`"0.25"` meaning a fraction, the result is a far stricter cap, which is the
safe direction.

```json
{
  "version": 1,
  "venues": ["hyperliquid", "binance"],
  "denylist": {"venues": [], "symbols": []},
  "max_order_notional": "5000",
  "min_order_notional": "10",
  "max_position_pct": "25",
  "max_venue_exposure_pct": "60",
  "cash_buffer_pct": "20",
  "leverage_enabled": false,
  "max_order_leverage": "3",
  "max_account_leverage": "2",
  "slippage_band_bps": "50",
  "max_mark_age_s": 30,
  "limit_price_tolerance_bps": "1",
  "daily_order_count": {"per_strategy": 20, "global": 100},
  "daily_realized_loss": "500",
  "dedupe_window_s": 300,
  "verdict_ttl_s": 120,
  "ticket_ttl_s": {"default": 60, "per_venue": {}}
}
```

The loader also checks the values against each other:
- `min_order_notional < max_order_notional`;
- `max_order_leverage ≥ 1` and `max_account_leverage ≥ 1`;
- `venues` is non-empty;
- every `per_venue` key appears in `venues`.

### 2.4 Context (`ctx.json`)

```json
{
  "equity": "10000",
  "free_collateral": "8000",
  "positions": [{"venue": "hyperliquid", "symbol": "BTC-PERP", "quantity": "0.05", "mark_price": "60000"}],
  "marks": {"hyperliquid:BTC-PERP": {"price": "60000", "at": "2026-12-08T12:00:00Z"}},
  "daily": {"date": "2026-12-08", "order_counts": {"strat-a": 3}, "global_count": 3, "realized_pnl": "-120"},
  "recent": [{"fingerprint": "…", "status": "placed", "at": "2026-12-08T11:58:00Z"}]
}
```

`equity` must be > 0. Position `quantity` is signed, with negative meaning
short. If `daily.date` is not today's UTC date, the counts and realized PnL are
treated as zero for today. The CLI adds the store's own records to `recent` and
to the daily counts. tradegate otherwise **trusts** the context; see FM-9.

---

## 3. Authorization state machine

Each **order** moves through these states, keyed by `order_id` with its
fingerprint pinned at evaluation. "Refusal" means the operation returns
`(False, reason)` or raises `EmissionRefused`, and the state does not change.

| From | To | Trigger | Guard / notes |
|---|---|---|---|
| — | `PROPOSED` | `check` receives the order | An audit record `proposal` is written. |
| `PROPOSED` | `BLOCKED` | `evaluate()` returns BLOCK | **Terminal.** No path leads from BLOCKED to anything else. |
| `PROPOSED` | `PASSED` | `evaluate()` returns PASS | The verdict is recorded in the store with `evaluated_at`. |
| `PASSED` | `PASSED` | `parse_approval` rejects the reply, or `authorize_under_mandate` refuses | The reason is returned verbatim and audited. The caller may ask again. |
| `PASSED` | `AUTHORIZED` | Mode A: `parse_approval` accepts | One reply authorizes one order. An `authorization` record is written. |
| `PASSED` | `AUTHORIZED` | Mode B: `authorize_under_mandate` accepts | Under the store lock: re-read the mandate, check coverage and budget, **write the decremented budget and the authorization (fsync)**, then audit `mandate_consumed`. Only after that does the caller emit. |
| `PASSED` | `EXPIRED` | `now − evaluated_at > verdict_ttl_s` | **Terminal** for this verdict. The order must be re-checked, which issues a new verdict. |
| `AUTHORIZED` | `TICKETED` | `emit_ticket` succeeds | Every guard in §4 holds. The ticket is written and audited, and the authorization and verdict are consumed (single-use). |
| `AUTHORIZED` | `AUTHORIZED` | `emit_ticket` refuses: kill switch, mandate revoked or expired mid-flight, fingerprint mismatch, replay | A refusal is audited. A retry can succeed only if the cause clears before the verdict TTL runs out. |
| `AUTHORIZED` | `EXPIRED` | verdict TTL runs out before emission | **Terminal.** Under Mode B the budget is **not** refunded: a crash loses budget rather than duplicating an authorization. |
| `TICKETED` | `PLACED` | the adapter returns a `Receipt` | The adapter re-checks the fingerprint, the ticket expiry and the kill switch, and confirms the ticket was never placed before. The receipt is audited. |
| `TICKETED` | `TICKET_EXPIRED` | `now > ticket.expires_at` before placement | **Terminal.** The adapter refuses the ticket. |
| `TICKETED` | `TICKETED` | the adapter refuses a replayed ticket | The ticket was already placed, so the refusal is audited. |

**Mandates** have their own lifecycle:

| From | To | Trigger | Guard / notes |
|---|---|---|---|
| — | `ACTIVE` | `mandate issue` | Validated per §5. `issued_at` is set to now by tradegate, never taken from the spec, and `budget_remaining` starts equal to `budget_notional`. |
| `ACTIVE` | `ACTIVE` | consumption | Decrements `budget_remaining`. A refusal on budget does not change the state. |
| `ACTIVE` | `EXHAUSTED` | `budget_remaining ≤ 0` | Derived state. Any order larger than the remaining budget is refused even before the mandate reaches EXHAUSTED. A mandate has no access to the limits, so it cannot use `min_order_notional` as its threshold. |
| `ACTIVE` / `EXHAUSTED` | `REVOKED` | `mandate revoke --reason` | **Terminal.** Sets `revoked_at` and is audited. Authorizations not yet emitted are refused at `emit_ticket`. |
| `ACTIVE` / `EXHAUSTED` | `EXPIRED` | `now ≥ expires_at` | **Terminal.** Checked at both authorize and emit. |

The **kill switch** has two states:
- `DISENGAGED → ENGAGED` happens when the file `<state-dir>/HALT` exists,
  whether it was made by `touch` or by `tradegate halt --reason`.
- `ENGAGED → DISENGAGED` happens only through `tradegate resume --reason`,
  which writes an audit record and then removes the file.

---

## 4. Tickets and the adapter boundary

`Ticket = (ticket_id, order, fingerprint, verdict, authorization, emitted_at, expires_at)`.

`expires_at = emitted_at + ticket_ttl_s.per_venue.get(venue, default)`, with a
default of 60s.

`emit_ticket(order, verdict, authorization, *, store, limits, now)` refuses by
raising `EmissionRefused(reason)` if any of the following holds. The checks run
in this order:
1. the kill switch is engaged;
2. `verdict.verdict != "PASS"`;
3. `verdict.fingerprint != fingerprint(order)` or `verdict.order_id != order.id`;
4. the verdict is not recorded in the store, which catches fabricated verdicts;
5. `now − verdict.evaluated_at > verdict_ttl_s`;
6. `authorization.fingerprint != fingerprint(order)` or `authorization.order_id != order.id`;
7. the authorization is not recorded in the store;
8. the authorization is in mandate mode and the mandate is now revoked or expired;
9. the authorization or the verdict has already produced a ticket;
10. a ticket for this fingerprint was emitted within `dedupe_window_s`.

Checks 1 and 9–10 run again under the store lock immediately before the write.

`adapters/base.py` holds `Adapter.place(ticket) -> Receipt` (abstract) and
nothing else. `adapters/dryrun.py` is the only implementation and returns
synthetic receipts. Real venue adapters live in the consuming repos.

---

## 5. Mandates (Mode B) and interactive approval (Mode A)

**`Mandate` fields:**
- `mandate_id`
- `issued_at`
- `expires_at`
- `venues`
- `symbols`
- `sides`
- `max_order_notional`
- `budget_notional`
- `budget_remaining`
- `max_leverage`
- `reduce_only_only`
- `strategy_ids`
- `revoked_at`

**Issuing.** A mandate is **invalid** at issue in any of these cases:
- `expires_at` is missing, naive, or not after `issued_at`;
- its lifetime is longer than 7 days;
- `venues`, `symbols`, `sides` or `strategy_ids` is empty or holds `"*"`, since
  there are no wildcards;
- `budget_notional` is ≤ 0;
- `max_order_notional` is ≤ 0 or greater than `budget_notional`;
- `max_leverage` is < 1;
- a Decimal field is not a string in JSON.

**Consuming: `authorize_under_mandate(order, mandate, state, *, verdict, now)`.**
1. The verdict must be a recorded PASS for this fingerprint. A mandate never
   widens a rule.
2. The mandate is re-read from the store under the lock. The caller's copy is
   never trusted.
3. The mandate must be unexpired and unrevoked.
4. The mandate must cover the order's venue, symbol, side and strategy, and
   the order's leverage must not exceed `max_leverage`.
5. If `reduce_only_only` is set, the order must be `reduce_only`.
6. `notional ≤ max_order_notional` and `notional ≤ budget_remaining`.
7. The fingerprint must not already be authorized.
8. If all of that holds, the decremented budget and the authorization record
   are written and fsynced, and then the `mandate_consumed` audit record is
   written with the mandate id, the fingerprint and `budget_remaining`.

**Interactive: `parse_approval(reply, order, batch_symbols)`.** The checks run
in this order and the first failure is returned:
1. The reply is empty or whitespace.
2. The first whitespace-delimited token, after trailing `.,!` is stripped and
   it is lowercased, is not `yes` or `y`.
3. The reply contains a batch word: `all`, `every`, `everything`, `rest`,
   `remaining`, `them`, `both`, `batch`, `each`.
4. A hedge or negation appears after the first word: `no`, `not`, `don't`
   (also `dont`), `wait`, `cancel`, `stop`, `but`, `maybe`, `later`, `hold`,
   `unless`, `if`.
5. The reply names a ticker other than this order's symbol, or names another
   symbol from the batch. A ticker counts as named when a token equals a
   batch symbol or the order's symbol, or one of their bases (the part before
   `-`, `/`, `_` or `:`, or the symbol with a `USDT`, `USDC`, `USD`, `BUSD` or
   `PERP` suffix removed). An ALL-CAPS alphabetic token of 2–10 characters
   other than `YES` or `Y` also counts.
6. A number in the reply fails to equal (exact Decimal equality) the order's
   quantity, notional or limit price. Symbol tokens are removed before
   numbers are scanned. `$` is stripped. Commas are accepted only as
   thousands separators (`1,000`). Any other comma makes the number
   ambiguous, and the reply is rejected.

Each rejection returns a human-readable reason string.

---

## 6. The ten most likely production failure modes

| # | Failure mode | Catcher |
|---|---|---|
| FM-1 | **The order changes after the decision.** The strategy bumps size, flips side or swaps symbol between `check` and placement, or a bug rebuilds the order from stale state. | The fingerprint binding. `emit_ticket` recomputes the fingerprint and compares it with both the verdict and the authorization. The adapter recomputes it again from the ticket. |
| FM-2 | **A batch is fine order by order but breaches a limit in aggregate**, for example three buys that are each under the position cap. | Sequential evaluation against a simulated context at worst plausible price: rules `max_position_pct`, `max_venue_exposure_pct`, `cash_buffer` and `max_leverage`. Intra-batch counting covers `daily_order_count`, and the in-batch `duplicate` check covers repeats. |
| FM-3 | **A double submit**: a retry after a timeout, a re-run cron, or a ticket replayed into the adapter. | The `duplicate` rule (dedupe window), single-use verdicts and authorizations, the per-fingerprint ticket check in `emit_ticket`, and the adapter's refusal of an already-placed ticket. |
| FM-4 | **A stale or missing mark** makes a market order look cheap or in band. | `slippage_band`: a missing or stale mark is a BLOCK, not a pass. `verdict_ttl_s` bounds how long a verdict built on that mark can be used. |
| FM-5 | **Limits are misconfigured**: the file is missing, empty, truncated, has a typo'd key, or mixes up fraction and percent. | `limits_unavailable` fails closed. Unknown keys are rejected, the cross-field checks run, and the percent semantics fail in the strict direction. |
| FM-6 | **An unattended runaway**: a strategy bug loops and proposes orders all night. | The mandate budget and per-order cap, the 7-day maximum lifetime, `daily_order_count`, `daily_realized_loss`, and the kill switch (`touch HALT`). |
| FM-7 | **An ambiguous human approval**, such as "ok do them all", "yes but half", "yes 0.5" when the size is 0.05, or 👍. | The strictness of `parse_approval`. Every rejection branch is tested separately. |
| FM-8 | **Numeric drift**: float rounding, or `1.5` vs `1.50` producing different or colliding fingerprints. | Decimal everywhere, the fixed 18-dp canonical form, quantization that traps `Inexact` instead of rounding, `malformed` for non-Decimal values, and the `grep "float("` gate. |
| FM-9 | **The context is wrong or stale**: positions out of date, realized loss understated, equity inflated. tradegate sees no venue. | **No catcher for the values the caller supplies.** tradegate trusts the context. Partial mitigations: daily order counts are raised to the store's own ticket count, and stale *marks* are caught (FM-4). Equity, positions and realized PnL are **not verified**. This is a known gap. |
| FM-10 | **An execution or attribution field drifts**: `time_in_force` (`gtc`→`ioc`) or `strategy_id` changes after authorization. | `time_in_force`: **caught.** It is fingerprinted (Phase 1 correction, 2026-12-08), so a changed TIF changes the fingerprint and `emit_ticket` refuses the ticket, exactly as in FM-1. `strategy_id`: **partially caught.** `emit_ticket` checks `order_id` against the verdict and the authorization, and the authorization records `strategy_id`, but a frozen `Order` rebuilt with the same id and a new `strategy_id` would still get through. |

Further gaps, stated plainly rather than given invented catchers:
- **Audit log rewritten wholesale.** Someone recomputes every hash and edits
  `audit.head`. The chain plus the head file catches edits, insertions,
  deletions and tail truncation, but not a full consistent rewrite. That needs
  an external anchor, which is out of scope for v1.
- **Mid-log tampering between verifications.** Every `append` checks the last record's hash and `audit.head`, and refuses to write if either is wrong. Verifying the whole chain on every write would cost O(n), so an edit to an older record is found only by `tradegate audit verify`. Consumers should run it on a schedule of 1 hour or longer and before reconciling.
- **Wall-clock skew.** Every TTL trusts the host clock.
- **Kill switch engaged by `touch`.** No audit record is written when the file
  appears, because no process is running then. The first refusal afterwards
  is audited as `emission_refused` with `kill_switch`.

---

## 7. Decisions not covered by the build prompt

1. **New files beyond the scaffold.** `core/limits.py` (limits loading),
   `core/state.py` (the state store, locking and atomic writes),
   `core/tickets.py` (`Ticket`, `Receipt`, `emit_ticket`) and `core/gate.py`
   (the orchestrator the CLI uses). The scaffolded files keep their stated
   roles.
2. **`context_unavailable`** fails closed the same way `limits_unavailable`
   does. Without it, a missing or invalid context would leave no rule able to
   evaluate.
3. **Decimal values must be JSON strings.** A JSON number in a Decimal field
   is malformed.
4. **Canonical case.** `venue` is lowercased and `symbol` is uppercased for
   the fingerprint, and venue matching is case-insensitive.
5. **One rule per verdict.** Rules run in a fixed order and the first BLOCK
   wins.
6. **Percent semantics** for `*_pct` limits, as described in §2.3.
7. **Exposure rules block only risk-increasing orders**, and a `reduce_only`
   order that would increase the position is malformed.
8. **Positions are keyed by `(venue, symbol)`.** The same asset on two venues
   counts as two positions.
9. **The once-only check in `emit_ticket`.** "A ticket for this fingerprint
   has already been emitted" is implemented as: each verdict and each
   authorization produces at most one ticket, ever, and no two tickets for one
   fingerprint are emitted within `dedupe_window_s`. Applied forever per
   fingerprint, the check would block legitimate repeated orders such as a
   daily DCA buy of the same size.
10. **TTL configuration.** `verdict_ttl_s` and `ticket_ttl_s` live in
    `limits.json`. The default verdict TTL is 120s so that a human has time to
    type a reply.
11. **`emit_ticket` takes keyword-only arguments** (`store`, `limits`, `now`)
    in addition to the three in the build prompt. `authorize_under_mandate`
    also takes `verdict` and `now`.
12. **Coverage tooling.** `pytest` stays the only declared dev dependency.
    `pytest-cov` sits in a separate optional `coverage` extra that is used
    only to measure acceptance gate 1.
13. **Locking.** State changes are serialised with `fcntl.flock`, which is
    standard library and POSIX-only. Windows is not supported in v1.
14. **CLI exit codes:**
    - `0`: OK
    - `1`: usage or internal error
    - `2`: at least one BLOCK
    - `3`: refusal (approval rejected, mandate refused or emission refused)
    - `4`: kill switch engaged
    - `5`: audit chain broken
15. **Duplicate order IDs within a batch** are BLOCKed as `malformed`. Each
    verdict is stored under its order id, so a second order with the same id
    would otherwise overwrite the first one's verdict.
16. **Limits snapshot per batch.** `check` stores the limits it used with the
    batch. `approve` emits under that snapshot, which is why it takes no
    `--limits` flag, and an order is ticketed under exactly the limits that
    passed it.
17. **Tail-only integrity check on append.** See the "Mid-log tampering" gap
    in §6. Any integrity failure on append stops all writes, and the CLI exits
    with code 5.
18. **Kill switch before mandate consumption.** When the switch is engaged,
    the mandate flow refuses *before* `authorize_under_mandate`, so no budget
    is burned during a halt. `approve` checks it before authorizing too.
19. **perps-lab is wired through a reference consumer**
    (`examples/perps_lab/consumer.py`), not by editing perps-lab. perps-lab is
    a Phase 0 scaffold with no code, an undecided stack, and RULES that forbid
    lane work before Phase 0. See INTEGRATION.md.
