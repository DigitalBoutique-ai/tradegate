"""Phase 5: kill switch."""

from __future__ import annotations

import os

import pytest

from tradegate.core import killswitch
from tradegate.core.authz import authorize_interactive
from tradegate.core.killswitch import KillSwitchError, disengage, engage, is_engaged
from tradegate.core.limits import parse_limits
from tradegate.core.tickets import EmissionRefused, emit_ticket
from tests.helpers import check_one, make_limits


def test_touch_is_enough_to_engage(store):
    assert not is_engaged(store.dir)
    (store.dir / "HALT").touch()
    assert is_engaged(store.dir)


def test_engaged_switch_blocks_emission_with_valid_verdict_and_authorization(gate, store):
    order, verdict, _ = check_one(gate)
    d = authorize_interactive(order, verdict, "yes", ["BTC-PERP"], store)
    assert d.ok
    (store.dir / "HALT").touch()
    with pytest.raises(EmissionRefused, match="kill switch engaged") as e:
        emit_ticket(order, verdict, d.authorization, store=store, limits=parse_limits(make_limits()))
    assert e.value.code == "kill_switch"
    assert store.tickets() == {}
    # Resuming lets the same valid pair through (within verdict TTL).
    disengage(store, "false alarm")
    emit_ticket(order, verdict, d.authorization, store=store, limits=parse_limits(make_limits()))


def test_engage_writes_file_and_audit(store):
    engage(store, "volatility spike")
    assert is_engaged(store.dir)
    assert "volatility spike" in (store.dir / "HALT").read_text()
    rec = store.audit.records()[-1]
    assert rec["kind"] == "killswitch_engaged" and rec["data"] == {"reason": "volatility spike", "already_engaged": False}


def test_engage_when_already_touched_keeps_file(store):
    (store.dir / "HALT").write_text("manual\n")
    engage(store, "confirming")
    assert (store.dir / "HALT").read_text() == "manual\n"
    assert store.audit.records()[-1]["data"]["already_engaged"] is True


def test_disengage_requires_reason_and_audits_before_removal(store):
    (store.dir / "HALT").write_text("touched by ops\n")
    for bad in ("", "   ", None):
        with pytest.raises(KillSwitchError, match="reason"):
            disengage(store, bad)
    assert is_engaged(store.dir)
    disengage(store, "incident resolved")
    assert not is_engaged(store.dir)
    rec = store.audit.records()[-1]
    assert rec["kind"] == "killswitch_disengaged"
    assert rec["data"] == {"reason": "incident resolved", "halt_note": "touched by ops"}


def test_disengage_when_not_engaged(store):
    with pytest.raises(KillSwitchError, match="not engaged"):
        disengage(store, "x")


def test_engage_requires_reason(store):
    with pytest.raises(KillSwitchError):
        engage(store, "")


def test_unreadable_halt_state_fails_closed(store, monkeypatch):
    def boom(path, *a, **k):
        raise PermissionError("denied")
    monkeypatch.setattr(killswitch.os, "stat", boom)
    assert is_engaged(store.dir)


def test_unreadable_halt_note_still_disengages(store, monkeypatch):
    (store.dir / "HALT").touch()
    real_read = type(store.dir / "HALT").read_text

    def read_text(self, *a, **k):
        if self.name == "HALT":
            raise OSError("io")
        return real_read(self, *a, **k)
    monkeypatch.setattr(type(store.dir / "HALT"), "read_text", read_text)
    disengage(store, "ok")
    assert not os.path.exists(store.dir / "HALT")
