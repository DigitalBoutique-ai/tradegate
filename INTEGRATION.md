# Integration

One rule holds for every consumer: **only a `Ticket` returned by tradegate may
reach an execution path.** A strategy proposes orders, tradegate decides, and
the consumer's own adapter places only what was ticketed. tradegate never
holds a consumer's keys.

## perps-lab: reference consumer built, drop-in pending

**Status (2026-12-08).** `~/Code/perps-lab` is a Phase 0 scaffold. Its
`00-start-here/SPEC.md` is entirely `TBD`, including §8 Stack, so it isn't even
settled that perps-lab is Python. It also has no execution path. Its
`RULES.md` forbids lane work before Phase 0 completes (rule 7) and reserves
"anything that places an order" for its owner (rule 6). This build therefore **did
not modify perps-lab**. The integration was built and tested on the tradegate
side instead:

- **`examples/perps_lab/consumer.py`** is the reference consumer. It works in
  four steps:
  1. It proposes orders.
  2. It calls the real `tradegate check` CLI out of process, optionally with
     `--mandate-id` for unattended paper runs.
  3. It reloads each returned ticket from tradegate's ledger. It does not
     trust stdout for this.
  4. It passes each ticket to `execute(ticket, adapter)`, which raises on
     anything that is not a `Ticket`.
- **`examples/perps_lab/limits.json`** and **`mandate.json`** are starting
  configurations.
- **`tests/test_integration.py`** runs the consumer end to end. A
  deliberately oversized order is BLOCKed and never executes. The two passing
  orders are ticketed under a mandate and placed through `DryRunAdapter`, and
  the audit chain verifies. Without a mandate, nothing executes.

**Drop-in, once perps-lab's spec settles its stack and execution path:**

1. Add tradegate as a dependency:
   `pip install -e ~/Code/tradegate`, or
   `pip install git+https://github.com/DigitalBoutique-ai/tradegate`.
2. Copy the shape of `consumer.run()` into perps-lab's execution lane.
   perps-lab's own adapter, which is paper-only per its RULES §3, implements
   `tradegate.adapters.base.Adapter`.
3. Its order book or broker module must accept `Ticket` objects only, and
   never raw order dicts.
4. perps-lab supplies the context: `equity`, `free_collateral`, `positions`,
   `marks`, `daily.realized_pnl`. tradegate **trusts** these numbers (SPEC
   FM-9), so they must come from the same source the execution lane reconciles
   against.
5. Run `tradegate audit verify` on a schedule of 1 hour or longer, and before
   any reconciliation.

**If perps-lab turns out not to be Python** (§8 leaves room for a Next.js
app): call the CLI as a subprocess. Treat exit code 0 as all tickets emitted,
2 as a BLOCK, 3 as a refusal and 4 as halted. Then hand the ticket JSON to the
adapter. Placement still has to verify the ticket against tradegate's ledger,
for example by shelling out to a future `tradegate place` command or calling a
Phase 7 HTTP shim. Do not port tradegate to TypeScript; that is out of scope
for v1.

## eth-terminal: not modified (integration points only)

Neither `eth-terminal` nor `altcoin-lab` exists under `~/Code` on the
build machine (AIs-Mac-Studio (2)), so the points below come from the build
prompt alone. Check them against the real code before wiring anything.

- **Order construction.** Wherever eth-terminal builds an order, build a
  `tradegate` `Order` with Decimal string fields, or the equivalent JSON.
  Remove any `float` from that path.
- **Existing guard code.** Delete the ad-hoc checks (max size, leverage,
  denylists) and express them as `limits.json` keys. Rules with no equivalent
  in SPEC §2.2 should be raised as a tradegate change, not re-added locally.
- **Approval UI.** If a human confirms trades in a dashboard, send the typed
  reply to `tradegate approve --order-id ID --reply "..."` and show the
  rejection reason verbatim. Never auto-convert a button click into `"yes"`
  without showing the order's symbol and amounts.
- **Execution.** The venue client stays in eth-terminal, behind an `Adapter`
  that accepts a `Ticket` and nothing else. Any key handling stays there.
- **Dashboards** (Next.js). Read state through the CLI (`ticket show`,
  `mandate show`, `audit verify`), or through the Phase 7 HTTP shim once it
  exists. Calling the CLI from a server route must not run on page render; see
  the Neon/compute rules in the consuming repo.

## altcoin-lab: not modified (integration points only)

- **Unattended strategies.** Use a mandate. Scope it to explicit symbols,
  sides and `strategy_ids`, with a budget sized to one day's intended risk and
  an `expires_at` of at most 7 days. Re-issue it deliberately rather than
  extending it.
- **Long-tail symbols.** Keep `slippage_band_bps` and `max_mark_age_s` tight.
  A stale or missing mark blocks the order by design.
- **Kill switch.** Point the ops runbook at `touch <state-dir>/HALT`, and at
  `tradegate resume --reason ...` with a written reason.
- **Execution, approval and guard removal** follow the same pattern as
  eth-terminal.
