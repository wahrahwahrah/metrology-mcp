"""Hash-chained audit.jsonl: append, chain links, tamper detection, lookup, verify."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from metrology_mcp.audit import GENESIS_HASH, AuditError, AuditLog, compute_record_hash


def _append(log: AuditLog, tool: str = "metrology_compute_gsd", v: int = 1, **kw) -> dict:
    args = {"camera": "dji_m4e_tele", "distance_m": 10}
    defaults = dict(tool=tool, arguments=args, inputs=[{"role": "image", "path": "/x.png", "sha256": "ab" * 32, "size_bytes": 10}],
                    sensor={"camera": "dji_m4e_tele"}, result={"ok": True, "v": v}, summary={"gsd_mm": 0.2},
                    warnings=[], flags=["F1"])
    defaults.update(kw)
    return log.append(**defaults)


def test_append_creates_chained_records(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    r1 = _append(log, v=1)
    r2 = _append(log, v=2)
    r3 = _append(log, v=3)
    assert [r["seq"] for r in (r1, r2, r3)] == [1, 2, 3]
    assert r1["prev_hash"] == GENESIS_HASH
    assert r2["prev_hash"] == r1["record_hash"] and r3["prev_hash"] == r2["record_hash"]
    assert r1["run_id"] == r1["record_hash"][:16]
    assert compute_record_hash(r1) == r1["record_hash"]
    lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3 and json.loads(lines[0])["seq"] == 1
    # result digest is the sha256 of the canonical result payload
    import hashlib

    assert r1["result_digest"] == hashlib.sha256(json.dumps({"ok": True, "v": 1}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_chain_continues_across_log_reopen(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    r1 = _append(log)
    log2 = AuditLog(path)
    r2 = _append(log2)
    assert r2["seq"] == 2 and r2["prev_hash"] == r1["record_hash"]
    ver = AuditLog(path).verify()
    assert ver["ok"] is True and ver["records"] == 2 and ver["last_hash"] == r2["record_hash"]


def test_verify_detects_tampering(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for i in range(4):
        _append(log, v=i)
    assert AuditLog(path).verify()["ok"] is True
    lines = path.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[1])
    rec["summary"]["gsd_mm"] = 999  # tamper without fixing the hash
    lines[1] = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ver = AuditLog(path).verify()
    assert ver["ok"] is False and ver["broken_at"] == 2
    assert any("record_hash" in e for e in ver["errors"])


def test_verify_detects_deleted_and_reordered_records(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for i in range(4):
        _append(log, v=i)
    lines = path.read_text(encoding="utf-8").splitlines()
    # remove record 2: seq 3 now follows seq 1 -> seq and prev_hash mismatch
    path.write_text("\n".join([lines[0], lines[2], lines[3]]) + "\n", encoding="utf-8")
    ver = AuditLog(path).verify()
    assert ver["ok"] is False and ver["broken_at"] == 3
    # restore and swap two records
    path.write_text("\n".join([lines[0], lines[2], lines[1], lines[3]]) + "\n", encoding="utf-8")
    ver2 = AuditLog(path).verify()
    assert ver2["ok"] is False and ver2["broken_at"] == 3
    # malformed JSON line
    path.write_text(lines[0] + "\n{not json}\n", encoding="utf-8")
    ver3 = AuditLog(path).verify()
    assert ver3["ok"] is False and any("not valid JSON" in e for e in ver3["errors"])


def test_verify_missing_or_empty_log(tmp_path):
    log = AuditLog(tmp_path / "nope.jsonl")
    ver = log.verify()
    assert ver["ok"] is False and ver["records"] == 0
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert AuditLog(empty).verify()["ok"] is True


def test_lookup_by_run_id_and_seq(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    r1 = _append(log, tool="metrology_list_sensors")
    r2 = _append(log, tool="metrology_measure_crack")
    log2 = AuditLog(path)
    assert log2.lookup(r2["run_id"])["seq"] == 2
    assert log2.lookup(r2["record_hash"])["seq"] == 2
    assert log2.lookup("2")["tool"] == "metrology_measure_crack"
    assert log2.lookup("ffffffffffffffff") is None
    assert log2.lookup("") is None
    assert [r["seq"] for r in log2.tail(1)] == [2]


def test_disabled_audit_is_a_noop(tmp_path):
    log = AuditLog(tmp_path / "a.jsonl", enabled=False)
    assert _append(log) is None
    assert not (tmp_path / "a.jsonl").exists()
    assert log.lookup("x") is None
    log_none = AuditLog(None)
    assert log_none.enabled is False and _append(log_none) is None


def test_record_is_strict_json_with_nan_sanitized(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    rec = _append(log, result={"ok": True, "x": float("nan")}, sensor={"distance_m": float("inf")})
    line = path.read_text(encoding="utf-8").strip()
    assert "NaN" not in line and "Infinity" not in line
    saved = json.loads(line)
    assert saved["sensor"]["distance_m"] is None and saved["record_hash"] == rec["record_hash"]
    assert AuditLog(path).verify()["ok"] is True


def test_oversized_arguments_are_truncated_with_digest(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    big = {"image_path": "x.png", "blob": "A" * 100_000}
    rec = _append(log, arguments=big)
    assert rec["arguments"]["_truncated"] is True
    assert rec["arguments"]["bytes"] > 100_000 and len(rec["arguments"]["sha256"]) == 64
    assert len(rec["arguments"]["preview"]) == 512
    assert len(path.read_text(encoding="utf-8").strip()) < 50_000
    assert AuditLog(path).verify()["ok"] is True
    rec2 = _append(log)
    assert rec2["seq"] == 2 and rec2["prev_hash"] == rec["record_hash"]
