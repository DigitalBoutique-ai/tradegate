"""Phase 5: hash-chained audit log."""

from __future__ import annotations

import json
from decimal import Decimal as D

import pytest

from tradegate.core.audit import GENESIS, AuditError, AuditLog, jsonable, record_hash, verify_log
from tests.helpers import T0, at


def fill(log: AuditLog, n: int = 3):
    for i in range(n):
        log.append("proposal", fingerprint=f"fp{i}", data={"i": i, "amount": D("1.50")}, now=at(i))


@pytest.fixture
def log(tmp_path):
    return AuditLog(tmp_path / "audit.jsonl", tmp_path / "audit.head")


def lines(log):
    return log.path.read_text().splitlines()


def write_lines(log, ls):
    log.path.write_text("\n".join(ls) + "\n")


def test_chain_links_and_verifies(log):
    fill(log)
    recs = log.records()
    assert [r["seq"] for r in recs] == [1, 2, 3]
    assert recs[0]["prev_hash"] == GENESIS
    assert recs[1]["prev_hash"] == recs[0]["hash"]
    assert all(record_hash(r) == r["hash"] for r in recs)
    assert recs[0]["data"]["amount"] == "1.50"
    assert log.verify().ok and log.verify().records == 3


def test_empty_log_verifies(log):
    assert log.verify().ok and log.verify().records == 0


def test_hand_edited_record_detected(log):
    fill(log)
    ls = lines(log)
    rec = json.loads(ls[1])
    rec["data"]["amount"] = "150.00"
    ls[1] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    write_lines(log, ls)
    res = log.verify()
    assert not res.ok and res.break_line == 2 and res.break_seq == 2
    assert "modified" in res.reason


def test_edit_with_recomputed_hash_breaks_next_link(log):
    fill(log)
    ls = lines(log)
    rec = json.loads(ls[0])
    rec["data"]["i"] = 99
    rec["hash"] = record_hash(rec)
    ls[0] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    write_lines(log, ls)
    res = log.verify()
    assert not res.ok and res.break_line == 2 and "prev_hash" in res.reason


def test_deleted_record_detected(log):
    fill(log)
    ls = lines(log)
    write_lines(log, [ls[0], ls[2]])
    res = log.verify()
    assert not res.ok and res.break_line == 2 and "sequence gap" in res.reason


def test_tail_truncation_detected_via_head(log):
    fill(log)
    write_lines(log, lines(log)[:2])
    res = log.verify()
    assert not res.ok and "truncated" in res.reason


def test_log_removed_but_head_present(log):
    fill(log)
    log.path.unlink()
    assert not log.verify().ok


@pytest.mark.parametrize("bad,reason", [("not json", "not valid JSON"), ('{"x":1}', "missing"), ("", "blank line")],
                         ids=["garbage", "missing-fields", "blank"])
def test_corrupt_line_detected(log, bad, reason):
    fill(log, 1)
    log.path.write_text(log.path.read_text() + bad + "\n" + ("" if bad else "x\n"))
    res = log.verify()
    assert not res.ok and reason in res.reason


def test_corrupt_head_detected(log):
    fill(log, 1)
    log.head_path.write_text("{")
    assert "audit.head is corrupt" in log.verify().reason


def test_verify_without_head_file(log):
    fill(log, 2)
    log.head_path.unlink()
    assert verify_log(log.path).ok


def test_append_refuses_on_tampered_last_record(log):
    fill(log, 2)
    ls = lines(log)
    rec = json.loads(ls[-1])
    rec["kind"] = "receipt"
    ls[-1] = json.dumps(rec)
    write_lines(log, ls)
    with pytest.raises(AuditError, match="fails its hash"):
        log.append("verdict", fingerprint=None, data={}, now=T0)


def test_append_refuses_on_head_mismatch(log):
    fill(log, 2)
    write_lines(log, lines(log)[:1])
    with pytest.raises(AuditError, match="does not match"):
        log.append("verdict", fingerprint=None, data={}, now=T0)


def test_append_refuses_when_log_deleted_but_head_remains(log):
    fill(log, 2)
    log.path.unlink()
    with pytest.raises(AuditError, match="refusing to append"):
        log.append("verdict", fingerprint=None, data={}, now=T0)


def test_append_refuses_unreadable_last_line(log):
    fill(log, 1)
    log.path.write_text(log.path.read_text() + "garbage\n")
    with pytest.raises(AuditError, match="unreadable"):
        log.append("verdict", fingerprint=None, data={}, now=T0)


@pytest.mark.parametrize("head", ["{", '{"seq": "1"}', "[]"], ids=["garbage", "wrong-type", "list"])
def test_append_refuses_corrupt_head(log, head):
    fill(log, 1)
    log.head_path.write_text(head)
    with pytest.raises(AuditError, match="audit.head is corrupt"):
        log.append("verdict", fingerprint=None, data={}, now=T0)


def test_long_records_tail_read(log):
    log.append("proposal", fingerprint=None, data={"blob": "x" * 10000}, now=T0)
    log.append("proposal", fingerprint=None, data={"blob": "y" * 10000}, now=T0)
    assert log.verify().ok and log.records()[-1]["seq"] == 2


def test_append_validation(log):
    with pytest.raises(ValueError, match="unknown audit kind"):
        log.append("whatever", fingerprint=None, data={}, now=T0)
    with pytest.raises(ValueError, match="timezone-aware"):
        log.append("verdict", fingerprint=None, data={}, now=T0.replace(tzinfo=None))


def test_jsonable_never_emits_floats():
    assert jsonable({"a": D("1.5"), "t": T0, "s": {"b", "a"}, "l": (1, "x")}) == \
        {"a": "1.5", "t": T0.isoformat(), "s": ["a", "b"], "l": [1, "x"]}
    with pytest.raises(TypeError, match="float"):
        jsonable({"x": 1.5})


def test_verify_result_dict(log):
    fill(log, 1)
    assert log.verify().to_dict() == {"ok": True, "records": 1, "break_line": None, "break_seq": None, "reason": None}
