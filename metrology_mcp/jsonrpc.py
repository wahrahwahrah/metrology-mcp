"""JSON-RPC 2.0 framing (NDJSON + Content-Length) and strict-JSON sanitisation.

Outgoing messages are always strict JSON: ``allow_nan=False`` everywhere and
:func:`sanitize` turns ``NaN`` / ``±Infinity`` floats (which can appear in
planner results for impossible targets) into ``null`` while recording their
paths in ``sanitized`` so the caller can report them as warnings.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any, BinaryIO, List, Optional

PARSE_ERROR = object()
EOF = object()
OVERSIZED = object()

MAX_MESSAGE_BYTES = 8 * 1024 * 1024
MAX_LINE_BYTES = 1 * 1024 * 1024  # a single NDJSON line longer than this is rejected before decoding


class JsonRpcError(Exception):
    """A JSON-RPC error to be returned to the client (code + message + optional data)."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)
        self.data = data


def error_response(req_id: Any, code: int, message: str, data: Any = None) -> dict:
    err: dict = {"code": int(code), "message": str(message)}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def sanitize(obj: Any, sanitized: Optional[List[str]] = None, path: str = "$") -> Any:
    """Recursively convert ``obj`` into strict-JSON-safe values.

    * non-finite floats (NaN, ±Inf) -> ``None`` (their path is appended to ``sanitized``)
    * numpy scalars / arrays -> python types
    * ``Path`` -> ``str``; tuples/sets -> list; unknown objects -> ``str``
    """
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        if math.isfinite(obj):
            return obj
        if sanitized is not None:
            sanitized.append(path)
        return None
    if isinstance(obj, dict):
        return {str(k): sanitize(v, sanitized, f"{path}.{k}") for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [sanitize(v, sanitized, f"{path}[{i}]") for i, v in enumerate(obj)]
    if isinstance(obj, Path):
        return str(obj)
    # numpy scalars / arrays (without importing numpy at module import time)
    item = getattr(obj, "item", None)
    if callable(item):
        try:
            return sanitize(item(), sanitized, path)
        except Exception:
            pass
    tolist = getattr(obj, "tolist", None)
    if callable(tolist):
        try:
            return sanitize(tolist(), sanitized, path)
        except Exception:
            pass
    return str(obj)


def dumps_strict(obj: Any) -> str:
    obj = sanitize(obj)
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def dumps_pretty(obj: Any) -> str:
    obj = sanitize(obj)
    return json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False)


def read_message(stream: BinaryIO) -> Any:
    """Read one JSON-RPC message from ``stream``.

    Accepts newline-delimited JSON (the MCP stdio convention) and
    ``Content-Length`` framed messages.  Returns the decoded message, or the
    sentinels ``EOF`` / ``PARSE_ERROR`` / ``OVERSIZED``.
    """
    while True:
        line = stream.readline(MAX_LINE_BYTES + 1)
        if not line:
            return EOF
        if len(line) > MAX_LINE_BYTES:
            # oversized NDJSON line: drain until newline, then reject
            while line and not line.endswith(b"\n"):
                line = stream.readline(MAX_LINE_BYTES)
            return OVERSIZED
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            try:
                length = int(stripped.split(b":", 1)[1].strip())
            except (ValueError, IndexError):
                return PARSE_ERROR
            if length < 0 or length > MAX_MESSAGE_BYTES:
                return OVERSIZED
            # consume remaining headers
            while True:
                hdr = stream.readline(MAX_LINE_BYTES)
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
                if not hdr.lower().startswith((b"content-type:", b"content-length:")):
                    # unknown header – stop at blank line at most
                    if hdr.strip() == b"":
                        break
            body = stream.read(length)
            if len(body) < length:
                return PARSE_ERROR
            try:
                return json.loads(body.decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, ValueError):
                return PARSE_ERROR
        try:
            text = stripped.decode("utf-8", errors="replace")
            return json.loads(text, parse_constant=_reject_constant)
        except (json.JSONDecodeError, ValueError):
            return PARSE_ERROR


def _reject_constant(token: str) -> Any:
    """Reject NaN / Infinity literals in incoming JSON (not valid JSON)."""
    raise ValueError(f"invalid JSON constant {token}")


def write_message(stream: BinaryIO, message: Any) -> None:
    data = dumps_strict(message).encode("utf-8") + b"\n"
    stream.write(data)
    stream.flush()


def log_err(msg: str) -> None:
    print(f"[metrology-mcp] {msg}", file=sys.stderr, flush=True)
