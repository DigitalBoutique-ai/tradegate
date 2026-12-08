"""``tradegate`` CLI: a thin argparse wrapper over ``tradegate.core.gate``.

Every command prints one JSON document on stdout. Exit codes (SPEC.md §7.14):

    0 ok
    1 usage or internal error
    2 at least one BLOCK
    3 refusal (approval rejected, mandate refused, emission refused)
    4 kill switch engaged
    5 audit chain broken
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from tradegate.core import killswitch
from tradegate.core.audit import AuditError, jsonable
from tradegate.core.gate import Gate
from tradegate.core.killswitch import KillSwitchError
from tradegate.core.limits import LimitsError, load_limits
from tradegate.core.mandate import MandateError, issue_mandate, load_mandate, revoke_mandate
from tradegate.core.orders import loads_json, orders_from_json
from tradegate.core.rules import ContextError
from tradegate.core.state import StateError

EXIT_OK, EXIT_ERROR, EXIT_BLOCK, EXIT_REFUSED, EXIT_HALTED, EXIT_AUDIT = 0, 1, 2, 3, 4, 5


def _out(payload: Any, stream=None) -> None:
    stream = stream or sys.stdout
    stream.write(json.dumps(jsonable(payload), indent=2, sort_keys=True) + "\n")


def _read_json_file(path: str) -> Any:
    return loads_json(Path(path).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


def cmd_check(args, gate: Gate) -> int:
    try:
        orders = orders_from_json(Path(args.orders).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        _out({"error": f"cannot read orders: {e}"})
        return EXIT_ERROR
    try:
        limits: Any = load_limits(args.limits)
    except LimitsError as e:
        limits = e  # fail closed: every order BLOCKs with limits_unavailable
    try:
        context: Any = _read_json_file(args.context)
    except FileNotFoundError:
        context = ContextError(f"context file not found: {args.context}")
    except (OSError, ValueError) as e:
        context = ContextError(f"context file unreadable: {e}")
    result = gate.check(orders, context, limits, mandate_id=args.mandate_id)
    _out(result.to_dict())
    if result.blocked:
        return EXIT_BLOCK
    if result.halted:
        return EXIT_HALTED
    if result.refusals:
        return EXIT_REFUSED
    return EXIT_OK


def cmd_approve(args, gate: Gate) -> int:
    res = gate.approve(args.order_id, args.reply)
    _out(res.to_dict())
    if res.ok:
        return EXIT_OK
    return EXIT_HALTED if res.code == "kill_switch" else EXIT_REFUSED


def cmd_ticket_show(args, gate: Gate) -> int:
    tickets = gate.tickets()
    if args.ticket_id:
        tickets = [t for t in tickets if t["ticket_id"] == args.ticket_id]
        if not tickets:
            _out({"error": f"ticket '{args.ticket_id}' not found"})
            return EXIT_ERROR
    _out({"tickets": tickets, "kill_switch_engaged": killswitch.is_engaged(gate.store.dir)})
    return EXIT_OK


def cmd_mandate_issue(args, gate: Gate) -> int:
    try:
        spec = _read_json_file(args.spec)
    except (OSError, ValueError) as e:
        _out({"error": f"cannot read mandate spec: {e}"})
        return EXIT_ERROR
    try:
        m = issue_mandate(spec, gate.store)
    except MandateError as e:
        _out({"error": str(e)})
        return EXIT_REFUSED
    _out({"mandate": m.to_dict()})
    return EXIT_OK


def cmd_mandate_revoke(args, gate: Gate) -> int:
    try:
        m = revoke_mandate(gate.store, args.mandate_id, args.reason)
    except MandateError as e:
        _out({"error": str(e)})
        return EXIT_REFUSED
    _out({"mandate": m.to_dict()})
    return EXIT_OK


def cmd_mandate_show(args, gate: Gate) -> int:
    m = load_mandate(gate.store, args.mandate_id)
    if m is None:
        _out({"error": f"mandate '{args.mandate_id}' not found"})
        return EXIT_ERROR
    _out({"mandate": m.to_dict(), "status": m.status(gate.clock())})
    return EXIT_OK


def cmd_audit_verify(args, gate: Gate) -> int:
    res = gate.store.audit.verify()
    _out(res.to_dict())
    return EXIT_OK if res.ok else EXIT_AUDIT


def cmd_halt(args, gate: Gate) -> int:
    try:
        rec = killswitch.engage(gate.store, args.reason)
    except KillSwitchError as e:
        _out({"error": str(e)})
        return EXIT_ERROR
    _out({"kill_switch_engaged": True, "audit_seq": rec["seq"]})
    return EXIT_OK


def cmd_resume(args, gate: Gate) -> int:
    try:
        rec = killswitch.disengage(gate.store, args.reason)
    except KillSwitchError as e:
        _out({"error": str(e)})
        return EXIT_REFUSED
    _out({"kill_switch_engaged": False, "audit_seq": rec["seq"]})
    return EXIT_OK


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--state-dir", default=argparse.SUPPRESS,
                        help="state directory (default .tradegate)")

    p = argparse.ArgumentParser(prog="tradegate", parents=[common],
                                description="Order authorization and risk gate. Never places orders, "
                                            "never handles credentials.")
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("check", parents=[common], help="evaluate a batch of proposed orders")
    c.add_argument("--orders", required=True)
    c.add_argument("--limits", required=True)
    c.add_argument("--context", required=True)
    c.add_argument("--mandate-id", default=None, help="authorize PASS orders under this mandate and emit tickets")
    c.set_defaults(func=cmd_check)

    t = sub.add_parser("ticket", parents=[common], help="tickets")
    tsub = t.add_subparsers(dest="ticket_command", required=True)
    ts = tsub.add_parser("show", parents=[common])
    ts.add_argument("--ticket-id", default=None)
    ts.set_defaults(func=cmd_ticket_show)

    a = sub.add_parser("approve", parents=[common], help="interactive approval of one PASS order")
    a.add_argument("--order-id", required=True)
    a.add_argument("--reply", required=True)
    a.set_defaults(func=cmd_approve)

    m = sub.add_parser("mandate", parents=[common], help="mandates")
    msub = m.add_subparsers(dest="mandate_command", required=True)
    mi = msub.add_parser("issue", parents=[common])
    mi.add_argument("--spec", required=True)
    mi.set_defaults(func=cmd_mandate_issue)
    mr = msub.add_parser("revoke", parents=[common])
    mr.add_argument("--mandate-id", required=True)
    mr.add_argument("--reason", required=True)
    mr.set_defaults(func=cmd_mandate_revoke)
    ms = msub.add_parser("show", parents=[common])
    ms.add_argument("--mandate-id", required=True)
    ms.set_defaults(func=cmd_mandate_show)

    au = sub.add_parser("audit", parents=[common], help="audit log")
    ausub = au.add_subparsers(dest="audit_command", required=True)
    av = ausub.add_parser("verify", parents=[common])
    av.set_defaults(func=cmd_audit_verify)

    h = sub.add_parser("halt", parents=[common], help="engage the kill switch")
    h.add_argument("--reason", required=True)
    h.set_defaults(func=cmd_halt)
    r = sub.add_parser("resume", parents=[common], help="disengage the kill switch")
    r.add_argument("--reason", required=True)
    r.set_defaults(func=cmd_resume)
    return p


def main(argv: Sequence[str] | None = None, *, clock=None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:  # argparse already printed usage to stderr
        return EXIT_ERROR if e.code else EXIT_OK
    state_dir = getattr(args, "state_dir", ".tradegate")
    try:
        gate = Gate(state_dir, clock)
        return args.func(args, gate)
    except (AuditError, StateError) as e:
        _out({"error": f"state or audit integrity failure: {e}"})
        return EXIT_AUDIT
    except Exception as e:  # pragma: no cover - last-resort guard: never a traceback instead of JSON
        _out({"error": f"internal error: {type(e).__name__}: {e}"})
        return EXIT_ERROR


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
