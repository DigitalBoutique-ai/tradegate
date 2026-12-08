"""Kill switch: the presence of ``<state-dir>/HALT`` halts all ticket emission.

Engaging needs nothing but a filesystem: ``touch <state-dir>/HALT`` works when
every other part of the system is broken. Disengaging is only possible through
``disengage()`` (CLI: ``tradegate resume --reason ...``), which writes an audit
record first and requires an explicit, non-empty reason.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any

HALT_FILENAME = "HALT"


class KillSwitchError(RuntimeError):
    pass


def halt_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / HALT_FILENAME


def is_engaged(state_dir: str | Path) -> bool:
    """True if the HALT file exists. Fails closed: if its presence cannot be
    determined (permissions, I/O error) the switch counts as engaged."""
    try:
        os.stat(halt_path(state_dir))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def engage(store: Any, reason: str, now: datetime | None = None) -> dict[str, Any]:
    if not isinstance(reason, str) or not reason.strip():
        raise KillSwitchError("halt requires a non-empty --reason")
    now = now or store.clock()
    with store.lock():
        p = halt_path(store.dir)
        already = is_engaged(store.dir)
        if not already:
            p.write_text(f"{now.isoformat()} {reason.strip()}\n", encoding="utf-8")
        return store.audit.append("killswitch_engaged", fingerprint=None,
                                  data={"reason": reason.strip(), "already_engaged": already}, now=now)


def disengage(store: Any, reason: str, now: datetime | None = None) -> dict[str, Any]:
    if not isinstance(reason, str) or not reason.strip():
        raise KillSwitchError("resume requires a non-empty --reason")
    now = now or store.clock()
    with store.lock():
        p = halt_path(store.dir)
        if not is_engaged(store.dir):
            raise KillSwitchError("kill switch is not engaged")
        try:
            halt_note = p.read_text(encoding="utf-8").strip()
        except OSError:
            halt_note = ""
        record = store.audit.append("killswitch_disengaged", fingerprint=None,
                                    data={"reason": reason.strip(), "halt_note": halt_note}, now=now)
        p.unlink()
        return record
