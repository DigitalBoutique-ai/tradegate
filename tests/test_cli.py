"""Phase 6: CLI. JSON on stdout, meaningful exit codes."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tradegate.cli import main
from tests.conftest import FakeClock
from tests.helpers import T0, make_context, make_limits, make_order, mandate_spec


@pytest.fixture
def env(tmp_path):
    clock = FakeClock()
    files = {}

    def write(name, obj):
        p = tmp_path / name
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj))
        files[name] = str(p)
        return str(p)

    write("limits.json", make_limits())
    write("ctx.json", make_context())
    write("orders.json", [make_order(id="a").to_dict(), make_order(id="b", symbol="ETH-PERP", quantity="0.2",
                                                                      limit_price="3000").to_dict()])
    write("mandate.json", mandate_spec())
    state = str(tmp_path / "state")

    def run(*argv):
        return main([*argv, "--state-dir", state], clock=clock)

    return type("Env", (), {"run": staticmethod(run), "write": staticmethod(write), "files": files,
                            "clock": clock, "state": Path(state), "tmp": tmp_path})


def out(capsys):
    return json.loads(capsys.readouterr().out)


def check(env, *extra, orders="orders.json", limits="limits.json", ctx="ctx.json"):
    return env.run("check", "--orders", env.files[orders], "--limits", env.files.get(limits, limits),
                   "--context", env.files.get(ctx, ctx), *extra)


def test_check_pass_pending_approval(env, capsys):
    assert check(env) == 0
    o = out(capsys)
    assert [v["verdict"] for v in o["verdicts"]] == ["PASS", "PASS"]
    assert o["pending_approval"] == ["a", "b"] and o["tickets"] == []


def test_check_block_exits_2(env, capsys):
    env.write("orders.json", [make_order(id="big", quantity="0.1", notional="6000").to_dict()])
    assert check(env) == 2
    assert out(capsys)["verdicts"][0]["rule_id"] == "max_order_notional"


def test_check_missing_limits_blocks_everything(env, capsys):
    assert check(env, limits="/nonexistent/limits.json") == 2
    o = out(capsys)
    assert {v["rule_id"] for v in o["verdicts"]} == {"limits_unavailable"}


def test_check_empty_limits_blocks(env, capsys):
    env.write("limits.json", "")
    assert check(env) == 2
    assert out(capsys)["verdicts"][0]["message"] == "BLOCK limits_unavailable: limits file is empty"


@pytest.mark.parametrize("ctx_text,detail", [(None, "not found"), ("{bad", "unreadable")], ids=["missing", "garbage"])
def test_check_bad_context_blocks(env, capsys, ctx_text, detail):
    if ctx_text is None:
        code = check(env, ctx="/nonexistent/ctx.json")
    else:
        env.write("ctx.json", ctx_text)
        code = check(env)
    assert code == 2
    v = out(capsys)["verdicts"][0]
    assert v["rule_id"] == "context_unavailable" and detail in v["message"]


def test_check_unreadable_orders_is_error(env, capsys):
    env.write("orders.json", "{nope")
    assert check(env) == 1
    assert "cannot read orders" in out(capsys)["error"]


def test_approve_flow_and_ticket_show(env, capsys):
    check(env)
    capsys.readouterr()
    assert env.run("approve", "--order-id", "a", "--reply", "yes BTC 0.01") == 0
    o = out(capsys)
    assert o["ok"] and o["ticket"]["order"]["id"] == "a"
    tid = o["ticket"]["ticket_id"]
    assert env.run("ticket", "show") == 0
    shown = out(capsys)
    assert [t["ticket_id"] for t in shown["tickets"]] == [tid] and shown["tickets"][0]["status"] == "open"
    assert env.run("ticket", "show", "--ticket-id", tid) == 0
    capsys.readouterr()
    assert env.run("ticket", "show", "--ticket-id", "nope") == 1
    capsys.readouterr()
    env.clock.advance(61)
    env.run("ticket", "show")
    assert out(capsys)["tickets"][0]["status"] == "expired"


def test_approve_rejection_exits_3(env, capsys):
    check(env)
    capsys.readouterr()
    assert env.run("approve", "--order-id", "a", "--reply", "yes all of them") == 3
    o = out(capsys)
    assert not o["ok"] and o["code"] == "rejected" and "batch word" in o["reason"]


def test_approve_names_other_batch_symbol(env, capsys):
    check(env)
    capsys.readouterr()
    assert env.run("approve", "--order-id", "a", "--reply", "yes ETH") == 3
    assert "ETH-PERP from the batch" in out(capsys)["reason"]


def test_approve_unknown_order(env, capsys):
    assert env.run("approve", "--order-id", "ghost", "--reply", "yes") == 3
    assert out(capsys)["code"] == "not_found"


def test_approve_blocked_order_has_no_pass_verdict(env, capsys):
    env.write("orders.json", [make_order(id="big", quantity="0.1", notional="6000").to_dict()])
    check(env)
    capsys.readouterr()
    assert env.run("approve", "--order-id", "big", "--reply", "yes") == 3
    assert out(capsys)["code"] == "not_found"


def test_approve_after_verdict_expiry(env, capsys):
    check(env)
    capsys.readouterr()
    env.clock.advance(121)
    assert env.run("approve", "--order-id", "a", "--reply", "yes") == 3
    assert "verdict expired" in out(capsys)["reason"]


def test_halt_blocks_approve_and_resume_requires_reason(env, capsys):
    check(env)
    assert env.run("halt", "--reason", "drill") == 0
    capsys.readouterr()
    assert env.run("approve", "--order-id", "a", "--reply", "yes") == 4
    assert out(capsys)["code"] == "kill_switch"
    assert env.run("resume", "--reason", "  ") == 3
    capsys.readouterr()
    assert env.run("resume", "--reason", "drill over") == 0
    assert out(capsys)["kill_switch_engaged"] is False


def test_halt_requires_reason(env, capsys):
    assert env.run("halt", "--reason", "") == 1
    assert "reason" in out(capsys)["error"]


def test_resume_when_not_halted(env, capsys):
    assert env.run("resume", "--reason", "x") == 3


def test_touch_halt_then_mandate_check_exits_4_without_spending_budget(env, capsys):
    env.run("mandate", "issue", "--spec", env.files["mandate.json"])
    (env.state / "HALT").touch()
    capsys.readouterr()
    assert check(env, "--mandate-id", "m1") == 4
    o = out(capsys)
    assert o["halted"] and o["tickets"] == []
    env.run("mandate", "show", "--mandate-id", "m1")
    assert out(capsys)["mandate"]["budget_remaining"] == "2000"


def test_mandate_issue_show_check_revoke(env, capsys):
    assert env.run("mandate", "issue", "--spec", env.files["mandate.json"]) == 0
    assert out(capsys)["mandate"]["budget_remaining"] == "2000"
    assert check(env, "--mandate-id", "m1") == 0
    o = out(capsys)
    assert len(o["tickets"]) == 2 and o["pending_approval"] == []
    assert env.run("mandate", "show", "--mandate-id", "m1") == 0
    shown = out(capsys)
    assert shown["mandate"]["budget_remaining"] == "800" and shown["status"] == "active"
    assert env.run("mandate", "revoke", "--mandate-id", "m1", "--reason", "done") == 0
    capsys.readouterr()
    assert env.run("mandate", "revoke", "--mandate-id", "m1", "--reason", "again") == 3
    capsys.readouterr()
    assert env.run("mandate", "show", "--mandate-id", "nope") == 1


def test_mandate_refusal_exits_3(env, capsys):
    env.write("mandate.json", mandate_spec(symbols=["ETH-PERP"]))
    env.run("mandate", "issue", "--spec", env.files["mandate.json"])
    capsys.readouterr()
    assert check(env, "--mandate-id", "m1") == 3
    o = out(capsys)
    assert "does not cover symbol 'BTC-PERP'" in o["refusals"]["a"] and len(o["tickets"]) == 1


def test_mandate_issue_invalid(env, capsys):
    env.write("mandate.json", mandate_spec(expires_at=None))
    assert env.run("mandate", "issue", "--spec", env.files["mandate.json"]) == 3
    assert "mandatory" in out(capsys)["error"]
    assert env.run("mandate", "issue", "--spec", "/nope.json") == 1


def test_audit_verify_ok_then_detects_hand_edit(env, capsys):
    check(env)
    capsys.readouterr()
    assert env.run("audit", "verify") == 0
    assert out(capsys)["ok"]
    log = env.state / "audit.jsonl"
    lines = log.read_text().splitlines()
    rec = json.loads(lines[1])
    rec["data"]["message"] = "PASS: edited by hand"
    lines[1] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    log.write_text("\n".join(lines) + "\n")
    assert env.run("audit", "verify") == 5
    res = out(capsys)
    assert not res["ok"] and res["break_line"] == 2 and res["break_seq"] == 2


def test_tampered_tail_refuses_further_writes(env, capsys):
    """Append validates the last record and audit.head (cheap, every write).
    Mid-log edits are found by ``audit verify``, not by append."""
    check(env)
    log = env.state / "audit.jsonl"
    lines = log.read_text().splitlines()
    lines[-1] = lines[-1].replace('"verdict":"PASS"', '"verdict":"BLOCK"')
    log.write_text("\n".join(lines) + "\n")
    capsys.readouterr()
    assert check(env) == 5
    assert "integrity failure" in out(capsys)["error"]


def test_usage_errors_exit_1(env, capsys):
    assert main(["check"]) == 1
    assert main(["bogus"]) == 1
    assert main(["--help"]) == 0
    capsys.readouterr()


def test_console_script_end_to_end(tmp_path):
    """Run the installed ``tradegate`` binary against real wall-clock time."""
    now = datetime.now(timezone.utc)
    order = make_order(id="live-1", proposed_at=now).to_dict()
    (tmp_path / "orders.json").write_text(json.dumps([order]))
    (tmp_path / "limits.json").write_text(json.dumps(make_limits()))
    ctx = make_context(daily={"date": now.date().isoformat(), "order_counts": {}, "global_count": 0, "realized_pnl": "0"})
    (tmp_path / "ctx.json").write_text(json.dumps(ctx))
    exe = Path(sys.executable).parent / "tradegate"
    state = tmp_path / "st"

    def run(*argv):
        return subprocess.run([str(exe), *argv, "--state-dir", str(state)], capture_output=True, text=True)

    r = run("check", "--orders", str(tmp_path / "orders.json"), "--limits", str(tmp_path / "limits.json"),
            "--context", str(tmp_path / "ctx.json"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(r.stdout)["pending_approval"] == ["live-1"]
    r = run("approve", "--order-id", "live-1", "--reply", "y")
    assert r.returncode == 0, r.stdout
    r = run("audit", "verify")
    assert r.returncode == 0 and json.loads(r.stdout)["records"] == 4
