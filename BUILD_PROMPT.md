# BUILD PROMPT — `tradegate`: order authorization and risk gate

## Mission

Build `tradegate`, a standalone Python package that sits between any strategy
that proposes orders and any adapter that places them. Nothing in this package
ever talks to an exchange. It decides whether an order is allowed, binds that
decision to the exact order, records the authorization, and emits a ticket an
adapter can execute. If the decision and the order drift apart by one field,
the ticket is dead.

This replaces ad-hoc guard code in `perps-lab`, `eth-terminal` and
`altcoin-lab` with one audited layer those repos import.

## Decisions already made — do not re-litigate these

- **Repo:** new repo, `DigitalBoutique-ai/tradegate`. Scaffold at
  `~/Code/tradegate`.
- **Language:** Python 3.11+, standard library only for the core
  (`tradegate/core/`). `pytest` is the only dev dependency. No pydantic, no
  FastAPI, no SQLAlchemy in core. Rationale: the strategy and research side
  (vectorbt, market-recorder, perps-lab) is already Python, and a zero-dependency
  core is auditable in one sitting.
- **State:** append-only JSONL audit log plus small JSON state files under a
  caller-supplied `--state-dir`. No database in v1. Postgres/Neon is a Phase 7
  adapter behind the same interface, not a core concern.
- **Interface:** a library API first, a CLI (`tradegate ...`) second. The CLI is
  a thin argparse wrapper that returns JSON on stdout and a meaningful exit code.
- **TypeScript client:** out of scope for v1. The Next.js dashboards call the
  CLI or the Phase 7 HTTP shim. Do not write a TS port.

## Non-goals — reject these if you find yourself drifting toward them

- No exchange API calls, no signing of transactions, no key handling. The
  package must have zero knowledge of credentials. If a function needs a secret
  to do its job, the design is wrong.
- No strategy logic, no indicators, no backtesting, no price fetching.
- No notifications, no email, no Slack, no Telegram.
- No web UI.

---

## Phase 0 — Spec and scaffold

Write `SPEC.md` at the repo root before writing code. It must contain:

1. The `Order` schema, field by field, with types and which fields are
   fingerprinted.
2. The full rule list from Phase 2 with each rule's identifier, its inputs, and
   its exact BLOCK message format.
3. The authorization state machine as a table: states, legal transitions, and
   what triggers each.
4. The ten failure modes you consider most likely in production, each with the
   rule or mechanism that catches it. If a failure mode has no catcher, say so
   explicitly in the spec rather than inventing one.

Scaffold:

```
tradegate/
  core/        fingerprint.py  orders.py  rules.py  authz.py  mandate.py  audit.py  killswitch.py
  adapters/    base.py  dryrun.py
  cli.py
tests/
  fixtures/
SPEC.md
README.md
pyproject.toml
```

Gate: `SPEC.md` is complete and the package imports cleanly. Stop and print the
spec summary before Phase 1.

---

## Phase 1 — Order schema and fingerprinting

`Order` is a frozen dataclass. Minimum fields:

`id`, `venue`, `symbol`, `side` (`buy`/`sell`), `order_type`
(`market`/`limit`), `quantity` (Decimal), `notional` (Decimal), `limit_price`
(Decimal or None), `leverage` (Decimal, default 1), `reduce_only` (bool),
`time_in_force`, `strategy_id`, `proposed_at` (UTC), `metadata` (dict).

Rules:

- All money and quantity fields are `Decimal`. Never `float`. A float anywhere
  in the order path is a build failure.
- `fingerprint(order) -> str` is a SHA-256 hex digest over a canonical
  serialization of the **economically material** fields only:
  venue, symbol, side, order_type, quantity, notional, limit_price, leverage,
  reduce_only. Not `id`, not `proposed_at`, not `metadata`.
- Canonicalization must be explicit and tested: fixed field order, Decimal
  normalized to a fixed exponent string, no locale, no JSON key-order
  dependence. Two orders that differ only in whitespace or Decimal
  representation (`1.50` vs `1.5`) must produce the same fingerprint. Two orders
  that differ in any material field must not.
- Write a property-style test that mutates each material field in turn and
  asserts the fingerprint changes, and mutates each non-material field and
  asserts it does not. Table-driven, one case per field, no loops hiding which
  field failed.

---

## Phase 2 — Rules engine

`evaluate(orders, context, limits) -> list[Verdict]`. A `Verdict` is
`(order_id, fingerprint, verdict, rule_id, message, evaluated_at)` where verdict
is `PASS` or `BLOCK`. A BLOCK is terminal for that order: it never reaches
authorization and never reaches an adapter.

Evaluate orders in submitted sequence, **applying each passed order to a
simulated copy of the context as if it had filled at its worst plausible
price**. A batch that is individually fine but collectively breaches a limit
must be caught. Test this explicitly with a three-order batch where orders 1 and
2 pass and order 3 breaches the aggregate.

Rules to implement, each with its own identifier and its own test:

- `denylist` — symbol or venue on the blocked list.
- `max_order_notional` — per-order ceiling.
- `min_order_notional` — dust floor; rejects orders too small to be worth fees.
- `max_position_pct` — position weight after the simulated fill exceeds cap.
- `max_venue_exposure_pct` — total exposure on one venue after fill.
- `cash_buffer` — free collateral after fill drops below the reserve.
- `max_leverage` — per-order and post-fill account leverage.
- `leverage_requires_opt_in` — any `leverage > 1` blocks unless explicitly enabled.
- `slippage_band` — a market order whose reference price is further than N bps
  from the last recorded mark is blocked. Stale mark (older than `max_mark_age_s`)
  is itself a BLOCK, not a pass.
- `daily_order_count` — per-strategy and global daily ceiling.
- `daily_realized_loss` — halt new risk-increasing orders once the day's realized
  loss breaches the limit. `reduce_only` orders remain permitted.
- `duplicate` — same fingerprint already authorized or placed within the
  dedupe window.
- `malformed` — schema violations, negative quantity, limit order with no price,
  unknown venue, non-Decimal numerics.

Limits come from a single `limits.json` validated on load. **Fail closed:** an
unparseable, missing, or partially-specified limits file blocks every order with
`rule_id=limits_unavailable`. There is no default-permissive path. Test that an
empty limits file blocks rather than passes.

---

## Phase 3 — Authorization: two modes

### Mode A — interactive (a human is present)

`parse_approval(reply, order, batch_symbols) -> (bool, reason)`. Deliberately
strict; being annoying here is the point.

Accept only when all hold:

- The reply's first word is `yes` or `y`. Nothing else qualifies — not `ok`,
  `sure`, `go`, `do it`, `send it`, `ship it`, a thumbs-up, or an empty reply.
- The reply contains no batch word: `all`, `every`, `everything`, `rest`,
  `remaining`, `them`, `both`, `batch`, `each`. One yes authorizes one order.
- The reply contains no hedge or negation after the first word: `no`, `not`,
  `don't`, `wait`, `cancel`, `stop`, `but`, `maybe`, `later`, `hold`, `unless`,
  `if`. A conditional yes is not a yes — return the reason so the caller asks again.
- If the reply names any ticker symbol, it names this order's symbol and no
  other symbol from the batch.
- If the reply contains any number, every number in it matches one of this
  order's own amounts (quantity, notional, or limit price) within exact Decimal
  equality after normalization. A reply quoting the wrong size is a rejection,
  not a pass.

Return the rejection reason as a string the caller can show verbatim. Test each
rejection branch separately, plus the exact-match acceptance path.

### Mode B — mandate (unattended, 24/7)

A strategy running at 03:00 cannot wait for a typed yes, and auto-approving
anything is how accounts get emptied. So: a **mandate** is a pre-authorization
with hard edges, issued once by a human, consumed by the machine.

`Mandate` fields: `mandate_id`, `issued_at`, `expires_at`, `venues`, `symbols`,
`sides`, `max_order_notional`, `budget_notional` (total), `budget_remaining`,
`max_leverage`, `reduce_only_only` (bool), `strategy_ids`, `revoked_at`.

`authorize_under_mandate(order, mandate, state) -> (bool, reason)`:

- Mandate must exist, be unexpired, unrevoked, and cover the order's venue,
  symbol, side, strategy and leverage.
- The order's notional must fit inside `budget_remaining`. On authorization,
  decrement `budget_remaining` **atomically, before the ticket is emitted** —
  write-then-emit, never emit-then-write. A crash between the two must lose the
  budget, not duplicate the authorization. Test with a simulated failure
  injected between the write and the emit.
- A mandate never widens a Phase 2 rule. Rules run first and independently; a
  mandate only substitutes for the human yes. If a rule blocks, the mandate is
  irrelevant. Test that a mandate cannot authorize a BLOCKed order.
- Expiry is a hard stop: `expires_at` must be mandatory, and a mandate issued
  without one is invalid. Max mandate lifetime is 7 days, enforced in code.
- Every mandate consumption writes an audit record naming the mandate, the
  fingerprint and the remaining budget.

---

## Phase 4 — Tickets and the adapter boundary

`Ticket` = the order, its fingerprint, the verdict that passed it, the
authorization record, and an `expires_at`. Ticket TTL default 60 seconds for
market orders, configurable per venue.

`emit_ticket(order, verdict, authorization) -> Ticket` must refuse to emit if:
the verdict's fingerprint does not equal the order's fingerprint; the verdict is
not PASS; the verdict is older than the verdict TTL; the authorization's
fingerprint does not match; the kill switch is engaged; or a ticket for this
fingerprint has already been emitted.

`adapters/base.py` defines `Adapter.place(ticket) -> Receipt` as an abstract
interface and nothing else. `adapters/dryrun.py` is the only implementation in
this repo: it validates the ticket, logs it, and returns a synthetic receipt.
Real venue adapters live in the consuming repos. State that boundary in the
README so nobody adds an exchange SDK here later.

---

## Phase 5 — Audit log and kill switch

- `audit.py`: append-only JSONL. Every proposal, verdict, authorization,
  mandate consumption, ticket emission, receipt and kill-switch change gets a
  record with a monotonic sequence number, UTC timestamp, and the fingerprint it
  concerns. Each record carries the SHA-256 of the previous record so tampering
  is detectable. `tradegate audit verify` walks the chain and reports the first
  break.
- `killswitch.py`: a single file whose presence halts all ticket emission
  immediately. Engaging it requires no dependencies and no running process —
  `touch` must be enough, so it works when everything else is broken. It can
  only be disengaged through the CLI, which writes an audit record and requires
  an explicit `--reason`. Test that an engaged switch blocks emission at the
  `emit_ticket` boundary even with a valid verdict and authorization.

---

## Phase 6 — CLI and integration

CLI commands, all JSON on stdout, non-zero exit on BLOCK or refusal:

```
tradegate check --orders orders.json --limits limits.json --context ctx.json
tradegate ticket show --state-dir .tradegate
tradegate approve --order-id ID --reply "yes"
tradegate mandate issue --spec mandate.json
tradegate mandate revoke --mandate-id ID --reason "..."
tradegate audit verify
tradegate halt --reason "..."    /    tradegate resume --reason "..."
```

Then wire one real consumer end to end: `perps-lab` proposes orders to
`tradegate check`, and only a returned ticket reaches its execution path. Do not
modify `eth-terminal` or `altcoin-lab` in this build — note the integration
points in `INTEGRATION.md` and stop.

---

## Acceptance gates — all must hold before you report done

1. `pytest` green, and coverage on `tradegate/core/` at or above 95%. Every rule
   in Phase 2 has at least one PASS test and one BLOCK test.
2. `grep -rn "float(" tradegate/core/` returns nothing.
3. No import of any third-party package anywhere under `tradegate/core/`.
4. Adversarial test suite exists and passes, covering at minimum: fingerprint
   collision attempts via field reordering and Decimal representation; a
   mutated order presented with a stale valid verdict; an expired mandate; a
   revoked mandate used mid-flight; budget exhaustion by one cent; a crash
   injected between budget write and ticket emit; a replayed ticket; an engaged
   kill switch; an empty limits file; a stale mark price; and every rejection
   branch of `parse_approval`.
5. `tradegate audit verify` detects a hand-edited audit record.
6. `README.md` states in its first paragraph that this package never places
   orders and never handles credentials.

Work phase by phase. At the end of each phase print: what you built, what you
tested, what you deliberately did not do, and any decision you made that the
spec did not cover. Then continue — do not wait for approval between phases
unless a gate fails or you hit a decision that changes the architecture.

---

## Corrections

- **2026-12-08, Phase 1:** `time_in_force` is economically material. Add it to
  the fingerprinted fields (after `reduce_only`). A `gtc`→`ioc` change after
  authorization alters execution and must invalidate the binding. This closes
  the FM-10 gap in SPEC.md.
