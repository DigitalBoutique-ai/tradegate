# tradegate

**tradegate never places orders and never handles credentials.** It holds no
exchange client, no signer, no API key and no secret, and it makes no network
calls. It sits between a strategy that proposes orders and an adapter that
places them. For each order it decides whether the order is allowed, binds
that decision to the exact order by fingerprint, records the authorization,
and emits a ticket that an adapter can execute. If the decision and the order
drift apart by a single material field, the ticket is refused.

It replaces ad-hoc guard code in `perps-lab`, `eth-terminal` and `altcoin-lab`
with one audited layer.

- **Spec:** [`SPEC.md`](SPEC.md) covers the order schema, the fingerprint,
  every rule and its message format, the state machine, and the failure modes
  and known gaps.
- **Integration:** [`INTEGRATION.md`](INTEGRATION.md) describes how the
  consuming repos wire in.
- **Core:** `tradegate/core/` uses the Python 3.11+ standard library only. You
  can audit it in one sitting.
- **Live demo:** https://tradegate-two.vercel.app runs a batch through
  tradegate in your browser. It is a thin wrapper (`api/check.py`,
  `public/index.html`) and is not part of the package: every request gets a
  throwaway state directory that is deleted before the response. Nothing
  persists, no exchange is contacted, and tickets are placed with the dry-run
  adapter only. `POST /api/check` takes `{orders, context, limits, mandate?}`;
  `GET /api/check?sample=1` returns a template.

## The adapter boundary: read this before adding code

`tradegate/adapters/base.py` defines one abstract method,
`Adapter.place(ticket) -> Receipt`. The only implementation in this repo is
`adapters/dryrun.py`, which validates a ticket, logs it, and returns a
synthetic receipt.

**Real venue adapters live in the consuming repos, never here.** Do not add an
exchange SDK, an HTTP client, a signing library, or anything that reads a key
to this package. If a function needs a secret to do its job, the design is
wrong. A test (`tests/test_tickets.py::test_no_exchange_sdk_or_network_imports_anywhere`)
fails when such imports appear.

## How an order flows

```
strategy ──orders──▶ check ──PASS──▶ authorize ──▶ emit_ticket ──Ticket──▶ adapter.place ──▶ Receipt
                       │               │               │
                     BLOCK          rejected        refused
                   (terminal)     (ask again)    (no ticket)
```

1. **`check`** evaluates a batch in sequence. Each order that passes is
   applied to a simulated account at its worst plausible price before the next
   order is evaluated, so a batch whose orders are fine individually but too
   big together is caught. A missing, empty or partial limits file blocks
   everything (`limits_unavailable`); there is no permissive default.
2. **Authorize** works in one of two modes.
   - **Interactive:** a human types a reply that starts with `yes` or `y`, and
     tradegate parses it strictly. Batch words, hedges, a different ticker or
     a wrong amount all reject the reply.
   - **Mandate:** a human pre-issues a bounded mandate, at most 7 days long,
     with a budget and explicit venues, symbols, sides and strategies. The
     machine consumes it. The budget is written to disk before a ticket can be
     emitted.
3. **`emit_ticket`** refuses unless every one of these holds:
   - the order, the PASS verdict and the authorization share one fingerprint;
   - the verdict is fresh and recorded;
   - the authorization is recorded and has not been used;
   - any mandate behind the authorization is still live;
   - the kill switch is not engaged.
4. **The adapter** places the ticket. `DryRunAdapter` re-checks the
   fingerprint, the ticket's expiry and the kill switch, and refuses a replay.

Every step appends to a hash-chained audit log.

## Install

```bash
uv venv -p 3.11 .venv
uv pip install -p .venv -e ".[dev,coverage]"
.venv/bin/pytest
```

`pytest` is the only declared dev dependency. `pytest-cov` is optional and is
used only to measure acceptance gate 1.

## CLI

Every command prints JSON on stdout. All commands take `--state-dir`, which
defaults to `.tradegate`.

```
tradegate check --orders orders.json --limits limits.json --context ctx.json [--mandate-id ID]
tradegate approve --order-id ID --reply "yes"
tradegate ticket show [--ticket-id ID]
tradegate mandate issue --spec mandate.json
tradegate mandate revoke --mandate-id ID --reason "..."
tradegate mandate show --mandate-id ID
tradegate audit verify
tradegate halt --reason "..."
tradegate resume --reason "..."
```

| Exit code | Meaning |
|---|---|
| 0 | OK |
| 1 | Usage or internal error |
| 2 | At least one order BLOCKed |
| 3 | Refusal: approval rejected, mandate refused, or emission refused |
| 4 | Kill switch engaged |
| 5 | Audit chain broken, or state integrity failure |

In JSON files, Decimal fields must be **strings** (`"0.01"`). A bare JSON
number in a Decimal field makes the order malformed, because any other tool
that reads the same file would parse it as a float. Example files are in
`examples/perps_lab/`. The full schemas are in SPEC.md §2.3 and §2.4.

## Kill switch

```bash
touch .tradegate/HALT                                   # works when everything else is broken
tradegate halt --reason "volatility spike"              # the same, plus an audit record
tradegate resume --reason "incident reviewed by ops"    # the only way back
```

While the switch is engaged, tickets are not emitted and the dry-run adapter
places nothing. Mandate budget is not consumed during a halt.

## Library API

```python
from tradegate.core.gate import Gate
from tradegate.core.orders import orders_from_json
from tradegate.core.limits import load_limits
from tradegate.adapters.dryrun import DryRunAdapter

gate = Gate(".tradegate")
result = gate.check(orders_from_json(text), context_dict, load_limits("limits.json"), mandate_id="m1")
for ticket in result.tickets:
    DryRunAdapter(gate.store).place(ticket)   # a real adapter lives in your repo
```

The lower-level pieces are importable on their own:
- `evaluate`
- `fingerprint`
- `parse_approval`
- `authorize_interactive`
- `authorize_under_mandate`
- `emit_ticket`

## State directory

`audit.jsonl` and `audit.head` hold the hash-chained log. `HALT` is the kill
switch. Small JSON ledgers sit beside them: `batches`, `verdicts`,
`authorizations`, `mandates` and `tickets`. Writes are atomic
(fsync + `os.replace`) and serialised with `fcntl.flock`, which makes the
package POSIX-only in v1. There is no database. A Postgres/Neon store is
planned for Phase 7, behind the same interface.

## Source & origin

- **Repo:** https://github.com/DigitalBoutique-ai/tradegate (public)
- **Origin machine:** AIs-Mac-Studio (2)
- **Local path:** `~/Code/tradegate` (home-relative)
- **Deploy:** the library and CLI are not deployed; consumers install them
  with `pip install`. The live demo is on Vercel, team Digital Boutique
  Projects (`digitalboutique`), project `tradegate`:
  https://tradegate-two.vercel.app. It is git-linked, so a push to `main`
  deploys production. The first production deploy was made with the CLI
  (`vercel deploy --prod`). It needs no env vars, database or cron.
- **Local-only setup:**
  - `.venv/`: a uv-managed Python 3.11.14 environment with `pytest` and
    `pytest-cov`.
  - `.tradegate/`: runtime state, gitignored.
  - `.vercel/` and `.env.local`: the Vercel CLI link and its short-lived
    `VERCEL_OIDC_TOKEN`, both gitignored. The app itself reads no env vars.
  - No Keychain items, no launchd jobs. tradegate holds no credentials by
    design.
- **Updated:** 2026-12-08, Claude Code (Opus 5.5), AIs-Mac-Studio (2)
