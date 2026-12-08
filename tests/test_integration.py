"""Phase 6: perps-lab reference consumer, end to end through the real CLI."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "perps_lab"))
import consumer  # noqa: E402

from tradegate.core.gate import Gate  # noqa: E402
from tradegate.core.mandate import issue_mandate  # noqa: E402
from tests.helpers import make_context  # noqa: E402

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "perps_lab"


def _ctx(tmp_path, now):
    ctx = make_context(daily={"date": now.date().isoformat(), "order_counts": {}, "global_count": 0,
                              "realized_pnl": "0"})
    p = tmp_path / "ctx.json"
    p.write_text(json.dumps(ctx))
    return str(p)


def test_only_tickets_reach_execution_under_mandate(tmp_path):
    now = datetime.now(timezone.utc)
    state = str(tmp_path / "state")
    spec = json.loads((EXAMPLE / "mandate.json").read_text())
    spec["expires_at"] = (now + timedelta(hours=1)).isoformat()
    issue_mandate(spec, Gate(state).store)

    out = consumer.run(state_dir=state, limits=str(EXAMPLE / "limits.json"), context=_ctx(tmp_path, now),
                       mandate_id="paper-1", now_iso=now.isoformat())
    assert out["check_exit_code"] == 2  # pl-3 blocked
    assert set(out["blocked"]) == {"pl-3"} and "max_order_notional" in out["blocked"]["pl-3"]
    assert len(out["receipts"]) == 2
    assert all(r["status"] == "dry_run_accepted" for r in out["receipts"])
    gate = Gate(state)
    assert {t["order"]["id"] for t in gate.tickets()} == {"pl-1", "pl-2"}
    assert all(t["status"] == "placed" for t in gate.tickets())
    assert gate.store.audit.verify().ok


def test_without_mandate_nothing_executes(tmp_path):
    now = datetime.now(timezone.utc)
    state = str(tmp_path / "state")
    out = consumer.run(state_dir=state, limits=str(EXAMPLE / "limits.json"), context=_ctx(tmp_path, now),
                       mandate_id=None, now_iso=now.isoformat())
    assert out["receipts"] == []
    assert out["pending_approval"] == ["pl-1", "pl-2"]


def test_execute_rejects_anything_but_a_ticket(tmp_path):
    with pytest.raises(TypeError, match="only tradegate Tickets"):
        consumer.execute({"order": "raw dict"}, adapter=None)  # type: ignore[arg-type]
