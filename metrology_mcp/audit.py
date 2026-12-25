"""Hash-chained ``audit.jsonl`` for every MCP tool call (reproducibility of safety reports).

Each line is one JSON record::

    {"schema": 1, "seq": 7, "ts": "2026-12-25T14:30:01.123Z", "tool": "metrology_measure_crack",
     "run_id": "9f3c…", "arguments": {...}, "inputs": [{"role": "image", "path": "...", "sha256": "...", "size_bytes": 123}],
     "sensor": {...}, "result_digest": "sha256(canonical result payload)", "summary": {...},
     "warnings": [...], "flags": [...], "is_error": false, "error": null,
     "prev_hash": "<record_hash of seq-1 or 64 zeros>", "record_hash": "<sha256 of the record without run_id/record_hash>"}

``record_hash`` binds the record to its predecessor, so editing or removing
any line breaks every hash that follows — ``metrology-mcp audit verify`` checks
the chain.  ``run_id`` is the first 16 hex characters of ``record_hash``; the
tools return it to the agent and ``metrology_explain_uncertainty(run_id=…)``
can look the call up again.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .jsonrpc import sanitize

GENESIS_HASH = "0" * 64
AUDIT_SCHEMA = 1
MAX_FIELD_BYTES = 32 * 1024  # arguments / summary / inputs above this are stored as a digest + preview
TAIL_READ_BYTES = 256 * 1024


def _canonical(obj: Any) -> str:
    return json.dumps(sanitize(obj), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"


def _cap_field(value: Any, limit: int = MAX_FIELD_BYTES) -> Any:
    """Keep a record line small: oversized fields become a digest + short preview (never lose the call)."""
    value = sanitize(value)
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(raw.encode("utf-8")) <= limit:
        return value
    return {"_truncated": True, "bytes": len(raw.encode("utf-8")),
            "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(), "preview": raw[:512]}


def compute_record_hash(record: Dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k not in ("record_hash", "run_id")}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


class AuditError(Exception):
    pass


class AuditLog:
    """Append-only JSONL log with a SHA-256 hash chain.  Thread-unsafe by design (single stdio server)."""

    def __init__(self, path: Optional[str | Path] = None, *, enabled: bool = True):
        self.enabled = bool(enabled) and path is not None
        self.path: Optional[Path] = Path(path).expanduser() if path is not None else None
        self._seq: Optional[int] = None
        self._last_hash: Optional[str] = None
        self.error: Optional[str] = None
        if self.enabled and self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self.enabled = False
                self.error = f"cannot create audit directory {self.path.parent}: {exc}"

    # ------------------------------------------------------------------ reading
    def read_records(self, strict: bool = True) -> List[Dict[str, Any]]:
        if self.path is None or not self.path.exists():
            return []
        out: List[Dict[str, Any]] = []
        with open(self.path, "r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError as exc:
                    if strict:
                        raise AuditError(f"audit log line {lineno} is not valid JSON: {exc.msg}")
                    continue
                if not isinstance(rec, dict):
                    if strict:
                        raise AuditError(f"audit log line {lineno} is not an object")
                    continue
                out.append(rec)
        return out

    def _ensure_tail(self) -> None:
        if self._seq is not None and self._last_hash is not None:
            return
        last: Optional[Dict[str, Any]] = None
        if self.path is not None and self.path.exists():
            try:
                with open(self.path, "rb") as fh:
                    # read the last non-empty line cheaply
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    chunk = min(size, TAIL_READ_BYTES)
                    fh.seek(size - chunk)
                    tail = fh.read().decode("utf-8", errors="replace").strip().splitlines()
                for line in reversed(tail):
                    if line.strip():
                        last = json.loads(line)
                        break
            except Exception as exc:
                # fall back to scanning the whole file before giving up
                try:
                    recs = self.read_records(strict=False)
                    last = recs[-1] if recs else None
                except Exception:
                    self.enabled = False
                    self.error = f"cannot read audit log tail: {exc}"
                    self._seq, self._last_hash = 0, GENESIS_HASH
                    return
        self._seq = int(last.get("seq", 0)) if last else 0
        self._last_hash = str(last.get("record_hash")) if last and last.get("record_hash") else GENESIS_HASH

    # ------------------------------------------------------------------ writing
    def append(self, *, tool: str, arguments: Any, inputs: Optional[List[Dict[str, Any]]] = None,
               sensor: Optional[Dict[str, Any]] = None, result: Any = None, summary: Optional[Dict[str, Any]] = None,
               warnings: Optional[List[str]] = None, flags: Optional[List[str]] = None,
               is_error: bool = False, error: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        if not self.enabled or self.path is None:
            return None
        try:
            self._ensure_tail()
            seq = int(self._seq or 0) + 1
            prev_hash = self._last_hash or GENESIS_HASH
            record: Dict[str, Any] = {
                "schema": AUDIT_SCHEMA,
                "seq": seq,
                "ts": _now_utc(),
                "tool": tool,
                "arguments": _cap_field(arguments if arguments is not None else {}),
                "inputs": _cap_field(inputs or []),
                "sensor": _cap_field(sensor or {}),
                "result_digest": hashlib.sha256(_canonical(result).encode("utf-8")).hexdigest(),
                "summary": _cap_field(summary or {}),
                "warnings": [str(w) for w in (warnings or [])],
                "flags": [str(f) for f in (flags or [])],
                "is_error": bool(is_error),
                "error": sanitize(error) if error is not None else None,
                "prev_hash": prev_hash,
            }
            record_hash = compute_record_hash(record)
            record["run_id"] = record_hash[:16]
            record["record_hash"] = record_hash
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:  # pragma: no cover
                    pass
            self._seq, self._last_hash = seq, record_hash
            return record
        except Exception as exc:  # never lose a tool result because the audit log failed
            self.error = f"audit append failed: {exc}"
            return None

    # ------------------------------------------------------------------ lookup / verify
    def lookup(self, run_id: str) -> Optional[Dict[str, Any]]:
        """Find a record by run_id (16 hex prefix) or by sequence number string."""
        if not run_id or self.path is None or not self.path.exists():
            return None
        rid = str(run_id).strip().lower()
        for rec in self.read_records(strict=False):
            if str(rec.get("run_id", "")).lower() == rid or str(rec.get("record_hash", "")).lower() == rid:
                return rec
        if rid.isdigit():
            for rec in self.read_records(strict=False):
                if int(rec.get("seq", -1)) == int(rid):
                    return rec
        return None

    def tail(self, n: int = 10) -> List[Dict[str, Any]]:
        recs = self.read_records(strict=False)
        return recs[-max(0, n):]

    def verify(self) -> Dict[str, Any]:
        """Verify sequence numbers, prev_hash links and record_hash values."""
        path = self.path
        result: Dict[str, Any] = {"ok": True, "path": str(path) if path else None, "records": 0,
                                  "broken_at": None, "errors": [], "last_hash": None}
        if path is None or not path.exists():
            result["errors"].append("audit log does not exist")
            result["ok"] = path is None  # no log configured is not a failure of the chain
            return result
        try:
            recs = self.read_records(strict=True)
        except AuditError as exc:
            result["ok"] = False
            result["errors"].append(str(exc))
            return result
        prev = GENESIS_HASH
        for i, rec in enumerate(recs):
            expected_seq = i + 1
            problems = []
            if rec.get("seq") != expected_seq:
                problems.append(f"seq {rec.get('seq')!r} != expected {expected_seq}")
            if rec.get("prev_hash") != prev:
                problems.append("prev_hash does not match the previous record")
            recomputed = compute_record_hash(rec)
            if rec.get("record_hash") != recomputed:
                problems.append("record_hash does not match the record content")
            if rec.get("run_id") != str(rec.get("record_hash", ""))[:16]:
                problems.append("run_id does not match record_hash prefix")
            if problems:
                result["ok"] = False
                result["broken_at"] = rec.get("seq", expected_seq)
                result["errors"].append(f"seq {rec.get('seq')}: " + "; ".join(problems))
                break
            prev = rec["record_hash"]
        result["records"] = len(recs)
        result["last_hash"] = prev if recs else None
        return result
