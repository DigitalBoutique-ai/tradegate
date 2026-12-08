"""Public demo endpoint for tradegate on Vercel.

    GET  /api/check            run the built-in sample batch, return request + result
    GET  /api/check?sample=1   return the sample request only (to edit and POST back)
    POST /api/check            run your own {orders, context, limits, mandate?}

Every request runs in a fresh temporary state directory that is deleted before
the response is sent. Nothing persists between requests and there is no
database. The demo, like tradegate itself, holds no credentials and talks to
no exchange: tickets are "placed" with the DryRunAdapter only.

Demo-only convenience (not tradegate semantics): the literal string "now" in
``context.marks[*].at``, ``orders[*].proposed_at`` and ``context.daily.date``
is replaced with the current UTC time/date, and a mandate without
``expires_at`` gets one hour. That keeps a saved request runnable: a market
order whose mark is older than ``max_mark_age_s`` BLOCKs by design.
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tradegate.adapters.dryrun import DryRunAdapter, PlacementRefused  # noqa: E402
from tradegate.core.audit import jsonable  # noqa: E402
from tradegate.core.gate import Gate  # noqa: E402
from tradegate.core.mandate import MandateError, issue_mandate  # noqa: E402
from tradegate.core.orders import loads_json, order_from_dict  # noqa: E402

MAX_BODY_BYTES = 64 * 1024
MAX_ORDERS = 25

SAMPLE_LIMITS: dict[str, Any] = {
    "version": 1,
    "venues": ["hyperliquid"],
    "denylist": {"venues": [], "symbols": []},
    "max_order_notional": "5000",
    "min_order_notional": "10",
    "max_position_pct": "25",
    "max_venue_exposure_pct": "60",
    "cash_buffer_pct": "20",
    "leverage_enabled": False,
    "max_order_leverage": "3",
    "max_account_leverage": "2",
    "slippage_band_bps": "50",
    "max_mark_age_s": 30,
    "limit_price_tolerance_bps": "1",
    "daily_order_count": {"per_strategy": 20, "global": 100},
    "daily_realized_loss": "500",
    "dedupe_window_s": 300,
    "verdict_ttl_s": 120,
    "ticket_ttl_s": {"default": 60, "per_venue": {}},
}


def _order(oid: str, symbol: str, qty: str, notional: str, limit: str) -> dict[str, Any]:
    return {"id": oid, "venue": "hyperliquid", "symbol": symbol, "side": "buy", "order_type": "limit",
            "quantity": qty, "notional": notional, "limit_price": limit, "leverage": "1",
            "reduce_only": False, "time_in_force": "gtc", "strategy_id": "demo", "proposed_at": "now"}


def sample_request() -> dict[str, Any]:
    return {
        "orders": [
            _order("demo-1", "BTC-PERP", "0.01", "600", "60000"),
            _order("demo-2", "ETH-PERP", "0.2", "600", "3000"),
            # Deliberately oversized: BLOCKed by max_order_notional.
            _order("demo-3", "BTC-PERP", "0.5", "30000", "60000"),
        ],
        "context": {
            "equity": "10000",
            "free_collateral": "10000",
            "positions": [],
            "marks": {
                "hyperliquid:BTC-PERP": {"price": "60000", "at": "now"},
                "hyperliquid:ETH-PERP": {"price": "3000", "at": "now"},
            },
            "daily": {"date": "now", "order_counts": {}, "global_count": 0, "realized_pnl": "0"},
            "recent": [],
        },
        "limits": copy.deepcopy(SAMPLE_LIMITS),
        "mandate": {
            "mandate_id": "demo-mandate",
            "venues": ["hyperliquid"],
            "symbols": ["BTC-PERP", "ETH-PERP"],
            "sides": ["buy", "sell"],
            "max_order_notional": "1000",
            "budget_notional": "5000",
            "max_leverage": "1",
            "reduce_only_only": False,
            "strategy_ids": ["demo"],
        },
    }


class DemoError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _fill_now(payload: dict[str, Any], now: datetime) -> None:
    iso = now.isoformat()
    for o in payload.get("orders") or []:
        if isinstance(o, dict) and o.get("proposed_at") == "now":
            o["proposed_at"] = iso
    ctx = payload.get("context")
    if isinstance(ctx, dict):
        marks = ctx.get("marks")
        if isinstance(marks, dict):
            for m in marks.values():
                if isinstance(m, dict) and m.get("at") == "now":
                    m["at"] = iso
        daily = ctx.get("daily")
        if isinstance(daily, dict) and daily.get("date") == "now":
            daily["date"] = now.date().isoformat()
    mandate = payload.get("mandate")
    if isinstance(mandate, dict) and "expires_at" not in mandate:
        mandate["expires_at"] = (now + timedelta(hours=1)).isoformat()


def run_demo(payload: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Run one batch through a throwaway Gate. Raises DemoError on a bad request."""
    if not isinstance(payload, dict):
        raise DemoError(400, "request body must be a JSON object")
    unknown = set(payload) - {"orders", "context", "limits", "mandate"}
    if unknown:
        raise DemoError(400, f"unknown top-level keys: {sorted(unknown)}")
    orders_raw = payload.get("orders")
    if not isinstance(orders_raw, list) or not orders_raw:
        raise DemoError(400, "orders must be a non-empty list")
    if len(orders_raw) > MAX_ORDERS:
        raise DemoError(400, f"at most {MAX_ORDERS} orders per demo request")

    now = now or datetime.now(timezone.utc)
    _fill_now(payload, now)
    orders = [order_from_dict(d) for d in orders_raw]

    with tempfile.TemporaryDirectory(prefix="tradegate-demo-") as state_dir:
        gate = Gate(state_dir, clock=lambda: now)
        mandate_id = None
        if payload.get("mandate") is not None:
            try:
                mandate_id = issue_mandate(payload["mandate"], gate.store).mandate_id
            except MandateError as e:
                raise DemoError(422, f"mandate refused: {e}") from None

        result = gate.check(orders, payload.get("context"), payload.get("limits"), mandate_id=mandate_id)

        adapter = DryRunAdapter(gate.store)
        placements = []
        for t in result.tickets:
            try:
                placements.append(adapter.place(gate.ticket(t.ticket_id)).to_dict())
            except PlacementRefused as e:  # pragma: no cover - defensive
                placements.append({"ticket_id": t.ticket_id, "refused": str(e)})

        audit = gate.store.audit.verify().to_dict()
        audit_records = len(list(gate.store.audit.records()))

    if result.blocked:
        outcome, cli_exit = "blocked", 2
    elif result.halted:
        outcome, cli_exit = "halted", 4
    elif result.refusals:
        outcome, cli_exit = "refused", 3
    else:
        outcome, cli_exit = "ok", 0
    return {
        "outcome": outcome,
        "cli_exit_code": cli_exit,
        "result": result.to_dict(),
        "dry_run_placements": placements,
        "audit": {**audit, "records": audit_records},
        "note": "Ephemeral demo: state was discarded after this request. No exchange was contacted.",
    }


class handler(BaseHTTPRequestHandler):  # Vercel's Python runtime looks for this name
    def _send(self, status: int, body: Any) -> None:
        data = (json.dumps(jsonable(body), indent=2, sort_keys=True) + "\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("X-Robots-Tag", "noindex")
        if status == 405:
            self.send_header("Allow", "GET, POST, OPTIONS")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        try:
            qs = parse_qs(urlparse(self.path).query)
            req = sample_request()
            if qs.get("sample"):
                self._send(200, req)
                return
            shown = copy.deepcopy(req)
            self._send(200, {"request": shown, **run_demo(req)})
        except Exception as e:  # never a traceback instead of JSON
            self._send(500, {"error": f"internal error: {type(e).__name__}"})

    def _method_not_allowed(self) -> None:
        self._send(405, {"error": "method not allowed: use GET or POST"})

    do_PUT = do_DELETE = do_PATCH = _method_not_allowed  # noqa: N815

    def do_HEAD(self) -> None:  # noqa: N802
        self.send_response(405)
        self.send_header("Allow", "GET, POST, OPTIONS")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Don't write request lines (client IPs, paths) to function logs.
        return

    def do_POST(self) -> None:  # noqa: N802
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._send(400, {"error": "empty body: POST a JSON object (GET ?sample=1 for a template)"})
            return
        if length > MAX_BODY_BYTES:
            self._send(413, {"error": f"body larger than {MAX_BODY_BYTES} bytes"})
            return
        try:
            payload = loads_json(self.rfile.read(length).decode("utf-8"))
        except RecursionError:
            self._send(400, {"error": "invalid JSON: nested too deeply"})
            return
        except (UnicodeDecodeError, ValueError) as e:
            self._send(400, {"error": f"invalid JSON: {str(e)[:200]}"})
            return
        try:
            self._send(200, run_demo(payload))
        except DemoError as e:
            self._send(e.status, {"error": str(e)})
        except Exception as e:  # never a traceback instead of JSON
            self._send(500, {"error": f"internal error: {type(e).__name__}"})
