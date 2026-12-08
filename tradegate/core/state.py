"""State directory: small JSON ledgers + the audit log + the kill-switch file.

Every mutation happens under an exclusive ``fcntl.flock`` on ``<dir>/lock`` and
every JSON write is atomic (temp file, fsync, ``os.replace``, fsync dir). A
corrupt ledger raises ``StateError``: callers fail closed.

Layout::

    <state-dir>/
      lock              flock target
      HALT              kill switch (presence = engaged)
      audit.jsonl       hash-chained audit log
      audit.head        last {seq, hash}
      batches.json      batch_id -> {limits snapshot, symbols, created_at}
      verdicts.json     order_id -> {order, verdict, batch_id}
      authorizations.json  authorization_id -> authorization
      mandates.json     mandate_id -> mandate
      tickets.json      ticket_id -> ticket (+ placed receipt)
"""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .audit import AuditLog, jsonable

Clock = Callable[[], datetime]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class StateError(RuntimeError):
    """A state file is unreadable or corrupt."""


LEDGERS = ("batches", "verdicts", "authorizations", "mandates", "tickets")


class StateStore:
    def __init__(self, state_dir: str | Path, clock: Clock | None = None):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.clock: Clock = clock or utcnow
        self.audit = AuditLog(self.dir / "audit.jsonl", self.dir / "audit.head")
        self._lock_fd: int | None = None
        self._lock_depth = 0
        # Test seam: called after a mandate budget write and before the caller
        # emits a ticket. Production code never sets it.
        self.fault_hook: Callable[[str], None] | None = None

    # ------------------------------------------------------------------ lock

    @contextmanager
    def lock(self) -> Iterator[None]:
        if self._lock_depth == 0:
            fd = os.open(self.dir / "lock", os.O_RDWR | os.O_CREAT, 0o644)
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._lock_fd = fd
        self._lock_depth += 1
        try:
            yield
        finally:
            self._lock_depth -= 1
            if self._lock_depth == 0 and self._lock_fd is not None:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)
                self._lock_fd = None

    # ------------------------------------------------------------- json io

    def _path(self, ledger: str) -> Path:
        if ledger not in LEDGERS:
            raise ValueError(f"unknown ledger {ledger!r}")
        return self.dir / f"{ledger}.json"

    def read(self, ledger: str) -> dict[str, Any]:
        p = self._path(ledger)
        try:
            text = p.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        try:
            data = json.loads(text)
        except ValueError:
            raise StateError(f"{p.name} is corrupt") from None
        if not isinstance(data, dict):
            raise StateError(f"{p.name} is corrupt")
        return data

    def write(self, ledger: str, data: dict[str, Any]) -> None:
        p = self._path(ledger)
        tmp = p.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(jsonable(data), f, sort_keys=True, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        fd = os.open(self.dir, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def put(self, ledger: str, key: str, value: dict[str, Any]) -> None:
        with self.lock():
            data = self.read(ledger)
            data[key] = jsonable(value)
            self.write(ledger, data)

    def get(self, ledger: str, key: str) -> dict[str, Any] | None:
        return self.read(ledger).get(key)

    # --------------------------------------------------------------- audit

    def append_audit(self, kind: str, *, fingerprint: str | None, data: dict[str, Any],
                     now: datetime | None = None) -> dict[str, Any]:
        with self.lock():
            return self.audit.append(kind, fingerprint=fingerprint, data=data, now=now or self.clock())

    # ------------------------------------------------------------- queries

    def verdict_entry(self, order_id: str) -> dict[str, Any] | None:
        return self.get("verdicts", order_id)

    def verdict_recorded(self, verdict: Any) -> bool:
        entry = self.verdict_entry(verdict.order_id)
        return entry is not None and entry.get("verdict") == jsonable(verdict.to_dict())

    def authorization_recorded(self, authorization: Any) -> bool:
        stored = self.get("authorizations", authorization.authorization_id)
        return stored is not None and stored == jsonable(authorization.to_dict())

    def authorization_for_verdict(self, order_id: str, fingerprint: str, evaluated_at: str) -> dict | None:
        for a in self.read("authorizations").values():
            if (a.get("order_id") == order_id and a.get("fingerprint") == fingerprint
                    and a.get("verdict_evaluated_at") == evaluated_at):
                return a
        return None

    def tickets(self) -> dict[str, Any]:
        return self.read("tickets")

    def recent_fingerprints(self, now: datetime, window_s: int) -> list[dict[str, Any]]:
        """Fingerprints authorized or ticketed within the window, newest status wins."""
        cutoff = now - timedelta(seconds=window_s)
        out: list[dict[str, Any]] = []
        # Tickets first, so the duplicate rule reports the most advanced status.
        for t in self.tickets().values():
            status = "placed" if t.get("placed_at") else "ticketed"
            when = t.get("placed_at") or t["emitted_at"]
            if datetime.fromisoformat(when) >= cutoff:
                out.append({"fingerprint": t["fingerprint"], "status": status, "at": when})
        for a in self.read("authorizations").values():
            at = datetime.fromisoformat(a["approved_at"])
            if at >= cutoff:
                out.append({"fingerprint": a["fingerprint"], "status": "authorized", "at": a["approved_at"]})
        return out

    def tickets_emitted_on(self, day: Any) -> dict[str, int]:
        """strategy_id -> count of tickets emitted on the given UTC date."""
        counts: dict[str, int] = {}
        for t in self.tickets().values():
            if datetime.fromisoformat(t["emitted_at"]).astimezone(timezone.utc).date() == day:
                sid = t["order"]["strategy_id"]
                counts[sid] = counts.get(sid, 0) + 1
        return counts
