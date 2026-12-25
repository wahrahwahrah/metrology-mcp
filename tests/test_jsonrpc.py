"""JSON-RPC framing and strict-JSON sanitisation."""
from __future__ import annotations

import io
import json
import math
from pathlib import Path

import numpy as np
import pytest

from metrology_mcp import jsonrpc
from metrology_mcp.jsonrpc import (
    EOF, MAX_LINE_BYTES, OVERSIZED, PARSE_ERROR, dumps_pretty, dumps_strict, error_response, read_message, sanitize,
    write_message,
)


def test_sanitize_non_finite_floats_become_null_and_are_recorded():
    bad = []
    obj = {"a": float("nan"), "b": [1.0, float("inf"), float("-inf")], "c": {"d": 2.5, "ok": "x"}}
    out = sanitize(obj, bad)
    assert out == {"a": None, "b": [1.0, None, None], "c": {"d": 2.5, "ok": "x"}}
    assert bad == ["$.a", "$.b[1]", "$.b[2]"]


def test_sanitize_handles_numpy_and_paths():
    ns = np.float32(1.5)
    ni = np.int64(7)
    arr = np.array([1.0, float("nan")])
    bad = []
    out = sanitize({"ns": ns, "ni": ni, "arr": arr, "p": Path("/tmp/x"), "t": (1, 2), "s": {3}}, bad)
    assert out["ni"] == 7 and out["p"] == "/tmp/x" and out["t"] == [1, 2] and out["arr"] == [1.0, None]
    assert isinstance(out["ns"], float) and abs(out["ns"] - 1.5) < 1e-6
    assert bad == ["$.arr[1]"]
    assert sanitize(np.bool_(True)) is True


def test_dumps_strict_never_emits_nan_or_infinity():
    s = dumps_strict({"x": float("nan"), "y": float("inf"), "z": 1.5})
    assert s == '{"x":null,"y":null,"z":1.5}'
    assert "NaN" not in s and "Infinity" not in s
    json.loads(s)
    # pretty variant
    p = dumps_pretty({"a": float("-inf")})
    assert "null" in p and "Infinity" not in p


def test_read_message_ndjson_and_blank_lines():
    buf = io.BytesIO(b'\n\n{"jsonrpc":"2.0","id":1,"method":"ping"}\n{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n')
    assert read_message(buf) == {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert read_message(buf) == {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    assert read_message(buf) is EOF


def test_read_message_content_length_framing():
    body = json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}).encode()
    buf = io.BytesIO(b"Content-Length: %d\r\nContent-Type: application/json\r\n\r\n" % len(body) + body + b"\n")
    assert read_message(buf) == {"jsonrpc": "2.0", "id": 3, "method": "ping"}
    assert read_message(buf) is EOF


def test_read_message_parse_errors_and_bad_framing():
    assert read_message(io.BytesIO(b"{not json}\n")) is PARSE_ERROR
    assert read_message(io.BytesIO(b"Content-Length: abc\r\n\r\n{}")) is PARSE_ERROR
    # truncated body
    assert read_message(io.BytesIO(b"Content-Length: 50\r\n\r\n{}")) is PARSE_ERROR
    # NaN / Infinity literals are not valid JSON
    assert read_message(io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":NaN}}\n')) is PARSE_ERROR
    assert read_message(io.BytesIO(b'{"a":Infinity}\n')) is PARSE_ERROR


def test_read_message_oversized_line_and_body(monkeypatch):
    monkeypatch.setattr(jsonrpc, "MAX_LINE_BYTES", 64)
    res = read_message(io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"' + b"x" * 200 + b'"}\n{"ok":1}\n'))
    assert res is OVERSIZED
    monkeypatch.setattr(jsonrpc, "MAX_LINE_BYTES", MAX_LINE_BYTES)
    big = b"Content-Length: 99999999999\r\n\r\n{}"
    assert read_message(io.BytesIO(big)) is OVERSIZED


def test_write_message_is_single_strict_json_line():
    buf = io.BytesIO()
    write_message(buf, {"jsonrpc": "2.0", "id": 1, "result": {"v": float("nan"), "w": "한글"}})
    line = buf.getvalue()
    assert line.endswith(b"\n") and line.count(b"\n") == 1
    assert b"NaN" not in line
    d = json.loads(line.decode("utf-8"))
    assert d["result"] == {"v": None, "w": "한글"}


def test_error_response_shape():
    err = error_response(5, -32602, "bad params", {"detail": 1})
    assert err == {"jsonrpc": "2.0", "id": 5, "error": {"code": -32602, "message": "bad params", "data": {"detail": 1}}}
    assert "data" not in error_response(None, -32700, "parse")["error"]


def test_read_message_line_boundary(monkeypatch):
    monkeypatch.setattr(jsonrpc, "MAX_LINE_BYTES", 32)
    ok = b'{"id":1,"method":"ping"}' + b" " * 7 + b"\n"
    assert len(ok) == 32
    assert read_message(io.BytesIO(ok)) == {"id": 1, "method": "ping"}
    too_long = b'{"id":1,"method":"ping"}' + b" " * 8 + b"\n"
    assert len(too_long) == 33
    assert read_message(io.BytesIO(too_long)) is OVERSIZED
