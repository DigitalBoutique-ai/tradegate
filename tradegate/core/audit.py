"""Append-only, hash-chained JSONL audit log. See SPEC.md §6 FM gaps.

Each record: ``{"seq", "ts", "kind", "fingerprint", "data", "prev_hash", "hash"}``.
``hash`` is SHA-256 over the canonical JSON of the record without ``hash``;
``prev_hash`` is the previous record's ``hash`` (64 zeros for the first). A
sidecar ``audit.head`` holds the last ``{seq, hash}`` so tail truncation is
detectable. ``verify`` walks the chain and reports the first break.

Appends must be serialized by the caller (``StateStore`` holds an flock).
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

GENESIS = "0" * 64

KINDS = (
    "proposal",
    "verdict",
    "approval_rejected",
    "authorization",
    "mandate_refused",
    "mandate_issued",
    "mandate_revoked",
    "mandate_consumed",
    "ticket_emitted",
    "emission_refused",
    "receipt",
    "placement_refused",
    "killswitch_engaged",
    "killswitch_disengaged",
)


class AuditError(RuntimeError):
    """The audit log cannot be appended to safely (tampered, truncated, corrupt)."""


def jsonable(value: Any) -> Any:
    """Convert Decimals and datetimes to strings, recursively. Never floats."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [jsonable(v) for v in value]
        return sorted(items) if isinstance(value, (set, frozenset)) else items
    if isinstance(value, float):
        raise TypeError("float in audit payload")
    return value


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def record_hash(record: dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _last_line(path: Path) -> str | None:
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return None
    if size == 0:
        return None
    with path.open("rb") as f:
        chunk = 4096
        pos = size
        buf = b""
        while pos > 0:
            step = min(chunk, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            stripped = buf.rstrip(b"\n")
            if b"\n" in stripped:
                return stripped.rsplit(b"\n", 1)[1].decode("utf-8")
        return buf.rstrip(b"\n").decode("utf-8")


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    records: int
    break_line: int | None = None
    break_seq: int | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "records": self.records, "break_line": self.break_line,
                "break_seq": self.break_seq, "reason": self.reason}


class AuditLog:
    def __init__(self, path: Path, head_path: Path | None = None):
        self.path = Path(path)
        self.head_path = Path(head_path) if head_path else self.path.with_suffix(".head")

    def _tail(self) -> tuple[int, str]:
        """(last seq, last hash), cross-checked against the head file."""
        line = _last_line(self.path)
        head = self._read_head()
        if line is None:
            if head is not None and head["seq"] != 0:
                raise AuditError("audit log is empty or missing but audit.head records "
                                 f"seq {head['seq']}: refusing to append")
            return 0, GENESIS
        try:
            rec = json.loads(line)
            seq, h = rec["seq"], rec["hash"]
        except (ValueError, KeyError, TypeError):
            raise AuditError("last audit record is unreadable: refusing to append") from None
        if record_hash(rec) != h:
            raise AuditError(f"last audit record (seq {seq}) fails its hash: refusing to append")
        if head is not None and (head["seq"] != seq or head["hash"] != h):
            raise AuditError(f"audit.head (seq {head['seq']}) does not match last record (seq {seq}): "
                             "refusing to append")
        return seq, h

    def _read_head(self) -> dict | None:
        try:
            head = json.loads(self.head_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except ValueError:
            raise AuditError("audit.head is corrupt: refusing to append") from None
        if not isinstance(head, dict) or not isinstance(head.get("seq"), int) or not isinstance(head.get("hash"), str):
            raise AuditError("audit.head is corrupt: refusing to append")
        return head

    def append(self, kind: str, *, fingerprint: str | None, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        if kind not in KINDS:
            raise ValueError(f"unknown audit kind {kind!r}")
        if now.tzinfo is None:
            raise ValueError("audit timestamp must be timezone-aware")
        seq, prev = self._tail()
        record: dict[str, Any] = {
            "seq": seq + 1,
            "ts": now.isoformat(),
            "kind": kind,
            "fingerprint": fingerprint,
            "data": jsonable(data),
            "prev_hash": prev,
        }
        record["hash"] = record_hash(record)
        line = (canonical_json(record) + "\n").encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        tmp = self.head_path.with_suffix(".head.tmp")
        tmp.write_text(canonical_json({"seq": record["seq"], "hash": record["hash"]}), encoding="utf-8")
        with tmp.open("rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp, self.head_path)
        _fsync_dir(self.head_path.parent)
        return record

    def records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return [json.loads(ln) for ln in self.path.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def verify(self) -> VerifyResult:
        return verify_log(self.path, self.head_path)


def verify_log(path: Path, head_path: Path | None = None) -> VerifyResult:
    """Walk the chain; report the first break (1-based line number)."""
    path = Path(path)
    head_path = Path(head_path) if head_path else path.with_suffix(".head")
    if not path.exists():
        if head_path.exists():
            return VerifyResult(False, 0, 1, None, "audit log missing but audit.head exists")
        return VerifyResult(True, 0)
    prev = GENESIS
    expected_seq = 1
    count = 0
    last: dict[str, Any] | None = None
    with path.open("r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            if not line.strip():
                return VerifyResult(False, count, lineno, None, "blank line in audit log")
            try:
                rec = json.loads(line)
            except ValueError:
                return VerifyResult(False, count, lineno, None, "record is not valid JSON")
            if not isinstance(rec, dict) or not {"seq", "hash", "prev_hash"} <= set(rec):
                return VerifyResult(False, count, lineno, None, "record missing seq/hash/prev_hash")
            seq = rec["seq"]
            if seq != expected_seq:
                return VerifyResult(False, count, lineno, seq, f"sequence gap: expected {expected_seq}, found {seq}")
            if rec["prev_hash"] != prev:
                return VerifyResult(False, count, lineno, seq, "prev_hash does not match previous record")
            if record_hash(rec) != rec["hash"]:
                return VerifyResult(False, count, lineno, seq, "record hash mismatch (record was modified)")
            prev = rec["hash"]
            expected_seq += 1
            count += 1
            last = rec
    try:
        head = json.loads(head_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        head = None
    except ValueError:
        return VerifyResult(False, count, count + 1, None, "audit.head is corrupt")
    if head is not None:
        last_seq = last["seq"] if last else 0
        last_hash = last["hash"] if last else GENESIS
        if not isinstance(head, dict) or head.get("seq") != last_seq or head.get("hash") != last_hash:
            return VerifyResult(False, count, count + 1, last_seq + 1,
                                f"log ends at seq {last_seq} but audit.head records seq "
                                f"{head.get('seq') if isinstance(head, dict) else '?'} (truncated?)")
    return VerifyResult(True, count)
