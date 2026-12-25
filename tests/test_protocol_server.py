"""JSON-RPC 2.0 / MCP protocol handling, stdio loop and tool result envelope."""
from __future__ import annotations

import io
import json

import pytest

from metrology_mcp import jsonrpc, server as server_mod
from metrology_mcp.audit import AuditLog
from metrology_mcp.jsonrpc import dumps_strict
from metrology_mcp.security import SecurityPolicy
from metrology_mcp.server import SERVER_INSTRUCTIONS, SUPPORTED_PROTOCOL_VERSIONS, build_server, validate_args
from metrology_mcp.tools import MetrologyTools

from conftest import rpc


def _tools_env(tmp_path, audit_enabled=True):
    data = tmp_path / "data"
    out = tmp_path / "out"
    data.mkdir()
    out.mkdir()
    policy = SecurityPolicy.from_args([data], [out])
    audit = AuditLog(tmp_path / "audit.jsonl", enabled=audit_enabled)
    tools = MetrologyTools(policy, audit=audit)
    return build_server(tools, audit=audit), audit, data, out


# --------------------------------------------------------------------------- dispatch
def test_initialize_ping_and_protocol_negotiation(tmp_path):
    server, *_ = _tools_env(tmp_path)
    r = rpc(server, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    res = r["result"]
    assert r["jsonrpc"] == "2.0" and r["id"] == 1
    assert res["protocolVersion"] == "2025-06-18"
    assert res["capabilities"] == {"tools": {"listChanged": False}}
    assert res["serverInfo"]["name"] == "metrology-mcp" and res["serverInfo"]["version"] == "0.1.0"
    assert res["instructions"] == SERVER_INSTRUCTIONS
    assert "guardrail" in res["instructions"].lower() and "sub-Nyquist" in res["instructions"]
    # older supported version echoed; unsupported request falls back to the latest
    assert rpc(server, "initialize", {"protocolVersion": "2024-11-05"})["result"]["protocolVersion"] == "2024-11-05"
    assert rpc(server, "initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == SUPPORTED_PROTOCOL_VERSIONS[0]
    assert rpc(server, "ping")["result"] == {}


def test_tools_list_has_six_metrology_tools(tmp_path):
    server, *_ = _tools_env(tmp_path)
    res = rpc(server, "tools/list")["result"]
    names = [t["name"] for t in res["tools"]]
    assert names == ["metrology_list_sensors", "metrology_compute_gsd", "metrology_plan_flight",
                     "metrology_measure_crack", "metrology_generate_gauge", "metrology_explain_uncertainty"]
    by = {t["name"]: t for t in res["tools"]}
    for t in res["tools"]:
        assert t["inputSchema"]["type"] == "object"
        assert t["description"] and len(t["description"]) > 40
        ann = t["annotations"]
        assert ann["destructiveHint"] is False and ann["openWorldHint"] is False
    assert by["metrology_list_sensors"]["annotations"]["readOnlyHint"] is True
    assert by["metrology_compute_gsd"]["annotations"]["readOnlyHint"] is True
    assert by["metrology_plan_flight"]["annotations"]["readOnlyHint"] is True
    assert by["metrology_explain_uncertainty"]["annotations"]["readOnlyHint"] is True
    assert by["metrology_measure_crack"]["annotations"]["readOnlyHint"] is False
    assert by["metrology_generate_gauge"]["annotations"]["readOnlyHint"] is False
    assert by["metrology_compute_gsd"]["inputSchema"]["required"] == ["camera", "distance_m"]
    assert by["metrology_measure_crack"]["inputSchema"]["required"] == ["image_path"]
    assert "anyOf" in by["metrology_explain_uncertainty"]["inputSchema"]
    assert "guardrail" in by["metrology_measure_crack"]["description"].lower()
    # tools/list output must be strict JSON
    dumps_strict(res)


def test_notifications_get_no_response(tmp_path):
    server, *_ = _tools_env(tmp_path)
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}) is None
    assert server.handle({"jsonrpc": "2.0", "method": "unknown/notification"}) is None


def test_invalid_requests_and_method_not_found(tmp_path):
    server, *_ = _tools_env(tmp_path)
    e = server.handle({"jsonrpc": "2.0", "id": 1, "method": "nope"})
    assert e["error"]["code"] == -32601 and e["id"] == 1
    assert server.handle({"id": 2, "method": "ping"})["error"]["code"] == -32600
    assert server.handle({"jsonrpc": "1.0", "id": 3, "method": "ping"})["error"]["code"] == -32600
    assert server.handle({"jsonrpc": "2.0", "id": 4})["error"]["code"] == -32600
    assert server.handle({"jsonrpc": "2.0", "id": 5, "method": ""})["error"]["code"] == -32600
    assert server.handle("not an object")["error"]["code"] == -32600
    assert server.handle({"jsonrpc": "2.0", "id": [], "method": "ping"})["error"]["code"] == -32600
    assert server.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": []})["error"]["code"] == -32602


def test_batch_requests(tmp_path):
    server, *_ = _tools_env(tmp_path)
    out = server.handle([
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ])
    assert isinstance(out, list) and [r["id"] for r in out] == [1, 2]
    assert server.handle([])["error"]["code"] == -32600
    only_notification = server.handle([{"jsonrpc": "2.0", "method": "notifications/initialized"}])
    assert only_notification is None


def test_tools_call_param_validation(tmp_path):
    server, *_ = _tools_env(tmp_path)
    e = rpc(server, "tools/call", {"name": "metrology_nope", "arguments": {}})
    assert e["error"]["code"] == -32602 and "unknown tool" in e["error"]["message"]
    e = rpc(server, "tools/call", {"arguments": {}})
    assert e["error"]["code"] == -32602
    e = rpc(server, "tools/call", {"name": "metrology_compute_gsd", "arguments": {}})
    assert e["error"]["code"] == -32602 and "missing required argument" in e["error"]["message"]
    e = rpc(server, "tools/call", {"name": "metrology_compute_gsd", "arguments": {"camera": "dji_m4e_tele", "distance_m": "far"}})
    assert e["error"]["code"] == -32602 and "must be a number" in e["error"]["message"]
    e = rpc(server, "tools/call", {"name": "metrology_plan_flight", "arguments": {"width_mm": 0.3, "grade": "B", "speed_mps": -1}})
    assert e["error"]["code"] == -32602
    e = rpc(server, "tools/call", {"name": "metrology_plan_flight", "arguments": {"width_mm": 0.3, "grade": "B", "camera": 5}})
    assert e["error"]["code"] == -32602 and "must be a string" in e["error"]["message"]
    e = rpc(server, "tools/call", {"name": "metrology_measure_crack", "arguments": {"image_path": "x.png", "max_cracks": 2.5}})
    assert e["error"]["code"] == -32602
    e = rpc(server, "tools/call", "nope")
    assert e["error"]["code"] == -32602
    # boolean is not accepted as a number
    e = rpc(server, "tools/call", {"name": "metrology_plan_flight", "arguments": {"width_mm": True}})
    assert e["error"]["code"] == -32602


def test_validate_args_anyof_and_extra_keys():
    schema = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "integer", "minimum": 1, "maximum": 3}},
              "anyOf": [{"required": ["a"]}, {"required": ["b"]}]}
    assert validate_args(schema, {"a": "x", "extra": 1}) == {"a": "x"}
    assert validate_args(schema, {"b": 2}) == {"b": 2}
    with pytest.raises(jsonrpc.JsonRpcError) as ei:
        validate_args(schema, {})
    assert ei.value.code == -32602 and "one of these is required" in ei.value.message
    with pytest.raises(jsonrpc.JsonRpcError):
        validate_args(schema, {"b": 5})
    with pytest.raises(jsonrpc.JsonRpcError):
        validate_args(schema, {"b": 1.5})
    with pytest.raises(jsonrpc.JsonRpcError):
        validate_args(schema, [])


# --------------------------------------------------------------------------- tools/call envelope + audit
def test_tools_call_envelope_and_audit_record(tmp_path):
    server, audit, _data, _out = _tools_env(tmp_path)
    r = rpc(server, "tools/call", {"name": "metrology_compute_gsd", "arguments": {"camera": "dji_m4e_tele", "distance_m": 10}})
    res = r["result"]
    assert res["isError"] is False
    assert res["content"][0]["type"] == "text"
    text_payload = json.loads(res["content"][0]["text"])
    assert text_payload == res["structuredContent"]
    assert text_payload["ok"] is True and text_payload["gsd"]["nadir_mm_per_px"] > 0
    run_id = text_payload["audit"]["run_id"]
    assert len(run_id) == 16 and text_payload["audit"]["logged"] is True
    assert text_payload["audit"]["record_hash"].startswith(run_id)
    # the text content is strict JSON (no NaN/Infinity)
    assert "NaN" not in res["content"][0]["text"] and "Infinity" not in res["content"][0]["text"]
    rec = audit.lookup(run_id)
    assert rec["tool"] == "metrology_compute_gsd" and rec["seq"] == 1
    assert rec["arguments"] == {"camera": "dji_m4e_tele", "distance_m": 10}
    assert rec["sensor"]["camera"] == "dji_m4e_tele" and rec["summary"]["gsd_mm"] > 0
    assert len(rec["result_digest"]) == 64 and rec["is_error"] is False
    assert audit.verify()["ok"] is True


def test_tool_errors_are_iserror_results_and_audited(tmp_path):
    server, audit, data, out = _tools_env(tmp_path)
    # domain error: unknown camera -> isError tool result (not a JSON-RPC error)
    r = rpc(server, "tools/call", {"name": "metrology_compute_gsd", "arguments": {"camera": "nope", "distance_m": 5}})
    res = r["result"]
    assert res["isError"] is True
    sc = res["structuredContent"]
    assert sc["ok"] is False and sc["error"]["code"] == "UNKNOWN_CAMERA" and sc["error"]["hint"]
    rec = audit.lookup(sc["audit"]["run_id"])
    assert rec["is_error"] is True and rec["error"]["code"] == "UNKNOWN_CAMERA"
    # security error: path outside the root
    r2 = rpc(server, "tools/call", {"name": "metrology_measure_crack", "arguments": {"image_path": "/etc/passwd"}})
    assert r2["result"]["isError"] is True
    assert r2["result"]["structuredContent"]["error"]["code"] == "PATH_NOT_ALLOWED"
    assert audit.verify()["ok"] is True and len(audit.read_records()) == 2


def test_server_without_audit_log(tmp_path):
    server, audit, _data, _out = _tools_env(tmp_path, audit_enabled=False)
    r = rpc(server, "tools/call", {"name": "metrology_list_sensors", "arguments": {}})
    sc = r["result"]["structuredContent"]
    assert sc["ok"] is True and sc["audit"]["logged"] is False and "run_id" not in sc["audit"]
    assert not (tmp_path / "audit.jsonl").exists()
    # explain with run_id is not possible without an audit log -> clean tool error
    r2 = rpc(server, "tools/call", {"name": "metrology_explain_uncertainty", "arguments": {"run_id": "abcdef1234567890"}})
    assert r2["result"]["isError"] is True and r2["result"]["structuredContent"]["error"]["code"] == "AUDIT_UNAVAILABLE"


def test_plan_flight_impossible_has_no_nan_in_json(tmp_path):
    server, *_ = _tools_env(tmp_path)
    r = rpc(server, "tools/call", {"name": "metrology_plan_flight", "arguments": {"width_mm": 0.05, "grade": "A", "speed_mps": 1.0}})
    text = r["result"]["content"][0]["text"]
    assert "NaN" not in text and "Infinity" not in text
    sc = r["result"]["structuredContent"]
    assert sc["recommendation"] is None
    json.loads(text)  # strict JSON parse


# --------------------------------------------------------------------------- stdio loop
def _lines(out: bytes):
    return [json.loads(line) for line in out.decode("utf-8").splitlines() if line.strip()]


def test_serve_stdio_full_conversation(tmp_path):
    server, audit, _data, _out = _tools_env(tmp_path)
    inp = b"\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}).encode(),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode(),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "metrology_list_sensors", "arguments": {}}}).encode(),
        b"{this is not json",
        b'{"jsonrpc":"2.0","id":4,"method":"unknown/method"}',
        json.dumps({"jsonrpc": "2.0", "id": 5, "method": "ping"}).encode(),
    ]) + b"\n"
    out = io.BytesIO()
    rc = server.serve_stdio(io.BytesIO(inp), out)
    assert rc == 0
    msgs = _lines(out.getvalue())
    assert [m.get("id") for m in msgs] == [1, 2, 3, None, 4, 5]
    assert msgs[0]["result"]["serverInfo"]["name"] == "metrology-mcp"
    assert len(msgs[1]["result"]["tools"]) == 6
    assert msgs[2]["result"]["structuredContent"]["count"] == 6
    assert msgs[3]["error"]["code"] == -32700
    assert msgs[4]["error"]["code"] == -32601
    assert msgs[5]["result"] == {}
    assert audit.verify()["ok"] is True and audit.verify()["records"] == 1
    # every stdout line is strict JSON, nothing else was printed
    assert all(line.startswith(b"{") for line in out.getvalue().splitlines())


def test_serve_stdio_content_length_framing(tmp_path):
    server, *_ = _tools_env(tmp_path)
    body = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}).encode()
    frame = b"Content-Length: %d\r\nContent-Type: application/json\r\n\r\n" % len(body) + body
    out = io.BytesIO()
    assert server.serve_stdio(io.BytesIO(frame + b"\n"), out) == 0
    msgs = _lines(out.getvalue())
    assert len(msgs) == 1 and msgs[0]["id"] == 9 and msgs[0]["result"] == {}


def test_serve_stdio_oversized_message_keeps_running(tmp_path, monkeypatch):
    server, *_ = _tools_env(tmp_path)
    monkeypatch.setattr(server_mod, "read_message", server_mod.read_message)
    monkeypatch.setattr(jsonrpc, "MAX_LINE_BYTES", 64)
    big = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"' + b"x" * 200 + b'"}}\n'
    ok = b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
    out = io.BytesIO()
    assert server.serve_stdio(io.BytesIO(big + ok), out) == 0
    msgs = _lines(out.getvalue())
    assert msgs[0]["error"]["code"] == -32600 and "maximum size" in msgs[0]["error"]["message"]
    assert msgs[1]["id"] == 2 and msgs[1]["result"] == {}


def test_tool_descriptions_helper():
    from metrology_mcp.server import tool_descriptions

    desc = tool_descriptions()
    assert len(desc) == 6 and desc[0]["name"] == "metrology_list_sensors" and "inputSchema" in desc[0]
