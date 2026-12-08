# Security

Report a vulnerability privately through GitHub:
**Security → Report a vulnerability** on
https://github.com/DigitalBoutique-ai/tradegate/security. Please don't open a
public issue for it.

## Scope

- **The `tradegate` package** (`tradegate/`): any way to get a ticket for an
  order that was not authorized, to reuse an authorization, to change an order
  after authorization without the fingerprint catching it, or to tamper with
  the audit log without `audit verify` detecting it. SPEC.md §6 lists the gaps
  that are already known.
- **The live demo** (`api/check.py`, `public/`) at
  https://tradegate-two.vercel.app: crashes, resource exhaustion, or anything
  that persists data between requests. The demo is stateless and holds no
  secrets by design.

tradegate holds no credentials and places no orders, so there are no keys to
leak. If you find code in this repo that reads a secret or contacts an
exchange, that is itself a bug: please report it.
