"""The Vercel demo endpoint (api/check.py): a thin, stateless wrapper over Gate."""

from __future__ import annotations

import importlib.util
import io
import json
import threading
from http.server import HTTPServer
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest

_spec = importlib.util.spec_from_file_location("demo_check", Path(__file__).resolve().parents[1] / "api" / "check.py")
demo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(demo)


def test_sample_blocks_oversized_and_tickets_the_rest_under_mandate():
    out = demo.run_demo(demo.sample_request())
    verdicts = {v["order_id"]: v for v in out["result"]["verdicts"]}
    assert verdicts["demo-3"]["verdict"] == "BLOCK" and verdicts["demo-3"]["rule_id"] == "max_order_notional"
    assert verdicts["demo-1"]["verdict"] == "PASS" and verdicts["demo-2"]["verdict"] == "PASS"
    assert {t["order"]["id"] for t in out["result"]["tickets"]} == {"demo-1", "demo-2"}
    assert [p["status"] for p in out["dry_run_placements"]] == ["dry_run_accepted"] * 2
    assert out["outcome"] == "blocked" and out["cli_exit_code"] == 2
    assert out["audit"]["ok"] and out["audit"]["records"] > 0


def test_without_mandate_nothing_is_ticketed():
    req = demo.sample_request()
    del req["mandate"]
    out = demo.run_demo(req)
    assert out["result"]["tickets"] == [] and out["dry_run_placements"] == []
    assert out["result"]["pending_approval"] == ["demo-1", "demo-2"]


def test_each_request_is_isolated_no_dedupe_across_requests():
    a = demo.run_demo(demo.sample_request())
    b = demo.run_demo(demo.sample_request())
    assert len(a["result"]["tickets"]) == len(b["result"]["tickets"]) == 2


def test_stale_mark_still_blocks_market_order():
    # SPEC §2 rule 8: mark checks (incl. staleness) apply to market orders only.
    req = demo.sample_request()
    req["orders"][0].update(order_type="market", limit_price=None)
    req["context"]["marks"]["hyperliquid:BTC-PERP"]["at"] = "2020-01-01T00:00:00+00:00"
    del req["mandate"]
    verdicts = {v["order_id"]: v for v in demo.run_demo(req)["result"]["verdicts"]}
    assert verdicts["demo-1"]["verdict"] == "BLOCK" and verdicts["demo-1"]["rule_id"] == "slippage_band"
    assert "old" in verdicts["demo-1"]["message"]


def test_missing_limits_fail_closed():
    req = demo.sample_request()
    req["limits"] = None
    out = demo.run_demo(req)
    assert all(v["rule_id"] == "limits_unavailable" for v in out["result"]["verdicts"])


@pytest.mark.parametrize("payload, status", [
    ([], 400),
    ({"orders": []}, 400),
    ({"orders": [{}] * 26}, 400),
    ({"orders": [{}], "extra": 1}, 400),
])
def test_bad_requests_rejected(payload, status):
    with pytest.raises(demo.DemoError) as e:
        demo.run_demo(payload)
    assert e.value.status == status


def test_bad_mandate_is_422():
    req = demo.sample_request()
    req["mandate"]["symbols"] = ["*"]
    with pytest.raises(demo.DemoError) as e:
        demo.run_demo(req)
    assert e.value.status == 422


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), demo.handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}/api/check"
    srv.shutdown()


def _post(url, body: bytes):
    try:
        with urlopen(Request(url, data=body, headers={"Content-Type": "application/json"})) as r:
            return r.status, json.loads(r.read())
    except HTTPError as e:
        return e.code, json.loads(e.read())


def test_http_get_sample_and_run(server):
    with urlopen(server + "?sample=1") as r:
        sample = json.loads(r.read())
    assert sample["orders"][0]["proposed_at"] == "now"
    with urlopen(server) as r:
        assert r.headers["Cache-Control"] == "no-store"
        assert json.loads(r.read())["outcome"] == "blocked"


def test_http_post_round_trip_and_float_rejection(server):
    status, out = _post(server, json.dumps(demo.sample_request()).encode())
    assert status == 200 and len(out["result"]["tickets"]) == 2

    req = demo.sample_request()
    body = json.dumps(req).replace('"notional": "600"', '"notional": 600', 1).encode()
    status, out = _post(server, body)
    v = out["result"]["verdicts"][0]
    assert status == 200 and v["verdict"] == "BLOCK" and v["rule_id"] == "malformed"


def test_http_errors(server):
    assert _post(server, b"{not json")[0] == 400
    assert _post(server, b"x" * (demo.MAX_BODY_BYTES + 1))[0] == 413
    assert _post(server, json.dumps({"orders": "nope"}).encode())[0] == 400


def _req(url, method, body=None):
    try:
        with urlopen(Request(url, data=body, method=method)) as r:
            return r.status, r.headers, r.read()
    except HTTPError as e:
        return e.code, e.headers, e.read()


def test_deeply_nested_json_is_400_not_a_crash(server):
    body = ('{"orders":' + "[" * 30000 + "]" * 30000 + "}").encode()
    status, out = _post(server, body)
    assert status == 400 and "nested too deeply" in out["error"]
    assert _post(server, json.dumps(demo.sample_request()).encode())[0] == 200  # still serving


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH"])
def test_other_methods_are_json_405(server, method):
    status, headers, body = _req(server, method, b"{}")
    assert status == 405 and json.loads(body)["error"].startswith("method not allowed")
    assert headers["Allow"] == "GET, POST, OPTIONS"


def test_sample_limits_are_not_shared_between_requests():
    a = demo.sample_request()
    a["limits"]["max_order_notional"] = "1"
    assert demo.sample_request()["limits"]["max_order_notional"] == "5000"


def test_page_has_no_inline_script_or_style_and_csp_is_strict():
    root = Path(__file__).resolve().parents[1]
    html = (root / "public" / "index.html").read_text()
    assert "<script>" not in html and "<style>" not in html and " on" + "click=" not in html
    headers = json.loads((root / "vercel.json").read_text())["headers"][0]["headers"]
    csp = next(h["value"] for h in headers if h["key"] == "Content-Security-Policy")
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
    assert "frame-ancestors 'none'" in csp and "default-src 'none'" in csp
