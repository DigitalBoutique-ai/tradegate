"""Reference perps-lab consumer: propose -> ``tradegate check`` -> ticket -> execution.

This is the integration perps-lab adopts once its Phase 0 spec settles its
stack and execution path (see INTEGRATION.md). It shows the one rule that
matters: **only a Ticket returned by tradegate reaches the execution path.**
A BLOCKed or unapproved order has no ticket, so it has nothing to execute.

Run:
    python examples/perps_lab/consumer.py --state-dir .tradegate \
        --limits examples/perps_lab/limits.json --context ctx.json --mandate-id paper-1

Execution uses tradegate's DryRunAdapter: perps-lab is paper-only (its RULES
§3), and real venue adapters live in perps-lab, never in tradegate.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from tradegate.adapters.base import Adapter
from tradegate.adapters.dryrun import DryRunAdapter
from tradegate.core.gate import Gate
from tradegate.core.tickets import Receipt, Ticket


def propose_orders(now_iso: str) -> list[dict[str, Any]]:
    """Stand-in for a perps-lab strategy. Decimals are strings, never floats."""
    return [
        {"id": "pl-1", "venue": "hyperliquid", "symbol": "BTC-PERP", "side": "buy", "order_type": "limit",
         "quantity": "0.01", "notional": "600", "limit_price": "60000", "leverage": "1", "reduce_only": False,
         "time_in_force": "gtc", "strategy_id": "perps-lab-paper", "proposed_at": now_iso, "metadata": {}},
        {"id": "pl-2", "venue": "hyperliquid", "symbol": "ETH-PERP", "side": "buy", "order_type": "limit",
         "quantity": "0.2", "notional": "600", "limit_price": "3000", "leverage": "1", "reduce_only": False,
         "time_in_force": "gtc", "strategy_id": "perps-lab-paper", "proposed_at": now_iso, "metadata": {}},
        # Deliberately oversized: tradegate blocks it, so it never reaches execute().
        {"id": "pl-3", "venue": "hyperliquid", "symbol": "BTC-PERP", "side": "buy", "order_type": "limit",
         "quantity": "0.5", "notional": "30000", "limit_price": "60000", "leverage": "1", "reduce_only": False,
         "time_in_force": "gtc", "strategy_id": "perps-lab-paper", "proposed_at": now_iso, "metadata": {}},
    ]


def tradegate_check(orders: list[dict], *, state_dir: str, limits: str, context: str,
                    mandate_id: str | None) -> tuple[int, dict]:
    """Call the CLI exactly as an out-of-process consumer would."""
    exe = shutil.which("tradegate") or str(Path(sys.executable).parent / "tradegate")
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(orders, f)
        orders_path = f.name
    argv = [exe, "check", "--orders", orders_path, "--limits", limits, "--context", context,
            "--state-dir", state_dir]
    if mandate_id:
        argv += ["--mandate-id", mandate_id]
    proc = subprocess.run(argv, capture_output=True, text=True)
    Path(orders_path).unlink(missing_ok=True)
    return proc.returncode, json.loads(proc.stdout)


def execute(ticket: Ticket, adapter: Adapter) -> Receipt:
    """perps-lab's execution path. Accepts a tradegate Ticket and nothing else."""
    if not isinstance(ticket, Ticket):
        raise TypeError("execution path accepts only tradegate Tickets")
    return adapter.place(ticket)


def run(*, state_dir: str, limits: str, context: str, mandate_id: str | None, now_iso: str) -> dict[str, Any]:
    code, result = tradegate_check(propose_orders(now_iso), state_dir=state_dir, limits=limits, context=context,
                                   mandate_id=mandate_id)
    gate = Gate(state_dir)
    adapter = DryRunAdapter(gate.store)
    receipts = []
    for t in result["tickets"]:
        ticket = gate.ticket(t["ticket_id"])  # re-load from tradegate's ledger, not from stdout
        receipts.append(execute(ticket, adapter).to_dict())
    return {
        "check_exit_code": code,
        "blocked": {v["order_id"]: v["message"] for v in result["verdicts"] if v["verdict"] == "BLOCK"},
        "pending_approval": result["pending_approval"],
        "refusals": result["refusals"],
        "receipts": receipts,
    }


def main() -> int:
    from datetime import datetime, timezone

    p = argparse.ArgumentParser()
    p.add_argument("--state-dir", default=".tradegate")
    p.add_argument("--limits", required=True)
    p.add_argument("--context", required=True)
    p.add_argument("--mandate-id", default=None)
    a = p.parse_args()
    out = run(state_dir=a.state_dir, limits=a.limits, context=a.context, mandate_id=a.mandate_id,
              now_iso=datetime.now(timezone.utc).isoformat())
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
