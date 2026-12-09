# Handoff

**Updated:** 2026-12-09 (end of day), Claude Code (Opus 5.5), AIs-Mac-Studio (2)

## Where things stand

- **The package is done through Phase 6 of BUILD_PROMPT.md.** All six acceptance
  gates pass (`./scripts/acceptance.sh`), with 472 tests and 98.5% core
  coverage. The user's `time_in_force` correction was applied in Phase 1.
- **Repo:** https://github.com/DigitalBoutique-ai/tradegate. It is **public**
  (the user asked for that on 2026-12-08). Secret scanning, push protection,
  Dependabot alerts and private vulnerability reporting are on.
- **Live demo:** https://tradegate-two.vercel.app, on Vercel team
  `digitalboutique`, project `tradegate`.
  - It is git-linked: **a push to `main` deploys production.**
  - `api/check.py` is a stateless wrapper. Each request gets a throwaway
    temp state dir, and tickets are placed with the DryRunAdapter only.
  - `public/` holds the page, with a strict CSP and no inline JS or CSS.
  - The demo lives outside `tradegate/`, so the core is untouched.
- **History was rewritten on 2026-12-08** to scrub a personal path
  (BUILD_PROMPT.md) and a name (INTEGRATION.md), then force-pushed.
  - A local tag `pre-scrub-backup` and a bundle in the session scratchpad
    hold the old history. Neither was pushed.

## Pick up next

1. **Firewall rate limit, staged but not published.**
   - The rule is "Rate limit demo API": `/api/` capped at 60 requests per
     minute per IP, returning 429 above that.
   - It needs the user's approval. The command is
     `vercel firewall publish --yes`, run from the repo.
   - Check `vercel firewall diff` first.
2. **perps-lab integration** (INTEGRATION.md). This waits on perps-lab's Phase 0
   deciding its stack. eth-terminal and altcoin-lab aren't on this machine.

The following are open, and each is the user's call:
- **Old commits.** GitHub still serves the pre-scrub commits by SHA until
  its cleanup runs. A GitHub Support request purges them sooner.
- **Commit email.** `thefirmla@gmail.com` is visible in the commits. It is
  the machine's git identity and must not be changed (GLOBAL.md). The
  zthebaron account's email-privacy setting would cover future commits.

## Decisions and why

- **The demo has no state, no database and no env vars,** so nothing can
  leak or accumulate. As a result, interactive approval can't be demoed;
  only mandate-driven tickets.
- **The demo replaces the literal `"now"`** in mark, order and daily
  timestamps with the current time. Otherwise a saved sample goes stale and
  BLOCKs. This is a demo convenience, not tradegate semantics.
- **The rate limit is generous** (60 per minute per IP; a page load makes 2
  API calls), and it is scoped to `/api/` so the page can never be
  throttled.

## Surprises

- **A stale mark does not BLOCK a limit order.** Per SPEC §2 rule 8, mark
  checks apply to market orders only. My first test assumed otherwise.
- **Deeply nested JSON raised `RecursionError`.** That is not a
  `ValueError`, so it escaped the handler and crashed the Vercel function.
  It is now a 400.
- **The Vercel Python runtime picked up the bare `api/check.py` handler
  fine,** even with the root `pyproject.toml` present. `vercel.json` sets
  `framework: null` and `outputDirectory: public`.
- **The Playwright MCP writes `.playwright-mcp/` into the repo root.** Delete
  it before committing.
