"""MCP stdio server (JSON-RPC 2.0) for crack metrology.

Implements the Model Context Protocol methods over newline-delimited JSON on
stdin/stdout (``Content-Length`` framing is accepted too):

* ``initialize`` (protocol version negotiation) + ``notifications/initialized``
* ``ping``
* ``tools/list``  — the six ``metrology_*`` tools with JSON-Schema input and annotations
* ``tools/call``  — validated arguments, structured tool result, audit-log append

Diagnostics go to stderr only.  Malformed input never kills the loop: parse
errors return ``-32700``, invalid requests ``-32600``, unknown methods
``-32601``, invalid params / unknown tools ``-32602``, and unexpected handler
exceptions ``-32603`` (or an ``isError`` tool result for domain errors).
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any, BinaryIO, Callable, Dict, List, Optional

from . import SERVER_NAME, SERVER_TITLE, __version__
from .audit import AuditLog
from .jsonrpc import (
    EOF, OVERSIZED, PARSE_ERROR, JsonRpcError, dumps_pretty, dumps_strict, error_response, log_err, read_message,
    sanitize, write_message,
)
from .schemas import TOOL_META, TOOL_SCHEMAS
from .security import SecurityError
from .tools import MetrologyTools, ToolInputError, ToolResult

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

SERVER_INSTRUCTIONS = (
    "Ground every crack measurement with this server instead of estimating from images by eye. "
    "Workflow: metrology_list_sensors (official vs derived specs) -> metrology_compute_gsd (or metrology_plan_flight to plan a flight) "
    "-> metrology_measure_crack (width + 95% CI + grade, sandboxed image path) -> metrology_explain_uncertainty (report-ready evidence, "
    "limits, do_not_claim list). Guardrail: metrology_measure_crack withholds every mm value when a crack is sub-Nyquist (< 1 px), "
    "grade C (detection only) or UNRESOLVABLE and returns a re-shoot plan instead — never invent, convert or quote a width for a "
    "blocked crack. Always state grade and 95% CI with any width, and never present the naive FWHM width as the measurement. "
    "Keep the audit.run_id of each measurement so the safety report can be reproduced. This is image metrology, not a structural "
    "safety verdict."
)


@dataclass
class Tool:
    name: str
    title: str
    description: str
    input_schema: Dict[str, Any]
    handler: Callable[[Dict[str, Any]], ToolResult]
    read_only: bool = True
    destructive: bool = False
    idempotent: bool = True
    open_world: bool = False

    def describe(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": self.read_only,
                "destructiveHint": self.destructive,
                "idempotentHint": self.idempotent,
                "openWorldHint": self.open_world,
            },
        }


# --------------------------------------------------------------------------- argument validation
def validate_args(schema: Dict[str, Any], args: Any) -> Dict[str, Any]:
    """Validate ``args`` against the subset of JSON Schema used by the tool definitions."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise JsonRpcError(-32602, "Invalid params: 'arguments' must be an object")
    for req in schema.get("required", []):
        if req not in args or args[req] is None:
            raise JsonRpcError(-32602, f"Invalid params: missing required argument '{req}'")
    any_of = schema.get("anyOf")
    if any_of:
        ok_any = False
        for alt in any_of:
            reqs = alt.get("required", [])
            if all(r in args and args[r] is not None for r in reqs):
                ok_any = True
                break
        if not ok_any:
            want = " or ".join("/".join(a.get("required", [])) for a in any_of)
            raise JsonRpcError(-32602, f"Invalid params: one of these is required: {want}")
    props = schema.get("properties", {})
    out: Dict[str, Any] = {}
    for key, value in args.items():
        spec = props.get(key)
        if not isinstance(spec, dict):
            # unknown extra keys are ignored (forward compatibility)
            continue
        t = spec.get("type")
        if value is None:
            if isinstance(t, list) and "null" in t:
                out[key] = None
                continue
            if "anyOf" in spec or key not in schema.get("required", []):
                out[key] = None
                continue
        if isinstance(t, list):
            if "null" in t and value is None:
                out[key] = None
                continue
            types = [x for x in t if x != "null"]
            t = types[0] if types else None
        if t == "string":
            if not isinstance(value, str):
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be a string")
            if "minLength" in spec and len(value) < spec["minLength"]:
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be at least {spec['minLength']} character(s)")
            if "enum" in spec and value not in spec["enum"]:
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be one of {spec['enum']}")
        elif t == "integer":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or (isinstance(value, float) and not value.is_integer()):
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be an integer")
            iv = int(value)
            if "minimum" in spec and iv < spec["minimum"]:
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be >= {spec['minimum']}")
            if "maximum" in spec and iv > spec["maximum"]:
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be <= {spec['maximum']}")
            if "enum" in spec and iv not in spec["enum"]:
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be one of {spec['enum']}")
            value = iv
        elif t == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be a number")
            fv = float(value)
            if fv != fv or fv in (float("inf"), float("-inf")):
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be a finite number")
            if "minimum" in spec and fv < spec["minimum"]:
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be >= {spec['minimum']}")
            if "maximum" in spec and fv > spec["maximum"]:
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be <= {spec['maximum']}")
            if "exclusiveMinimum" in spec and fv <= spec["exclusiveMinimum"]:
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be > {spec['exclusiveMinimum']}")
            if "exclusiveMaximum" in spec and fv >= spec["exclusiveMaximum"]:
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be < {spec['exclusiveMaximum']}")
            value = value if isinstance(value, int) and not isinstance(value, bool) else float(value)
        elif t == "boolean":
            if not isinstance(value, bool):
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be a boolean")
        elif t == "array":
            if not isinstance(value, list):
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be an array")
            if "minItems" in spec and len(value) < spec["minItems"]:
                raise JsonRpcError(-32602, f"Invalid params: '{key}' needs at least {spec['minItems']} item(s)")
            if "maxItems" in spec and len(value) > spec["maxItems"]:
                raise JsonRpcError(-32602, f"Invalid params: '{key}' accepts at most {spec['maxItems']} item(s)")
            item_spec = spec.get("items")
            if isinstance(item_spec, dict):
                it = item_spec.get("type")
                for i, item in enumerate(value):
                    if it == "number":
                        if isinstance(item, bool) or not isinstance(item, (int, float)) or item != item or item in (float("inf"), float("-inf")):
                            raise JsonRpcError(-32602, f"Invalid params: '{key}[{i}]' must be a finite number")
                        if "exclusiveMinimum" in item_spec and item <= item_spec["exclusiveMinimum"]:
                            raise JsonRpcError(-32602, f"Invalid params: '{key}[{i}]' must be > {item_spec['exclusiveMinimum']}")
                        if "maximum" in item_spec and item > item_spec["maximum"]:
                            raise JsonRpcError(-32602, f"Invalid params: '{key}[{i}]' must be <= {item_spec['maximum']}")
                    elif it == "string" and not isinstance(item, str):
                        raise JsonRpcError(-32602, f"Invalid params: '{key}[{i}]' must be a string")
        elif t == "object":
            if not isinstance(value, dict):
                raise JsonRpcError(-32602, f"Invalid params: '{key}' must be an object")
        elif "enum" in spec and value not in spec["enum"]:
            raise JsonRpcError(-32602, f"Invalid params: '{key}' must be one of {spec['enum']}")
        out[key] = value
    return out


# --------------------------------------------------------------------------- server
class McpServer:
    def __init__(self, tools: List[Tool], *, name: str = SERVER_NAME, version: str = __version__,
                 title: str = SERVER_TITLE, instructions: str = SERVER_INSTRUCTIONS,
                 audit: Optional[AuditLog] = None):
        self.name = name
        self.version = version
        self.title = title
        self.instructions = instructions
        self.tools: Dict[str, Tool] = {t.name: t for t in tools}
        self.tool_order: List[str] = [t.name for t in tools]
        self.audit = audit

    # ------------------------------------------------------------------ JSON-RPC dispatch
    def handle(self, message: Any) -> Any:
        if isinstance(message, list):
            if not message:
                return error_response(None, -32600, "Invalid Request: empty batch")
            responses = [r for r in (self._handle_single(item) for item in message) if r is not None]
            return responses if responses else None
        return self._handle_single(message)

    def _handle_single(self, msg: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(msg, dict):
            return error_response(None, -32600, "Invalid Request: message must be a JSON object")
        has_id = "id" in msg
        req_id = msg.get("id") if has_id else None
        if has_id and not (req_id is None or isinstance(req_id, (str, int, float)) and not isinstance(req_id, bool)):
            return error_response(None, -32600, "Invalid Request: id must be a string, number or null")
        if msg.get("jsonrpc") != "2.0":
            return error_response(req_id, -32600, "Invalid Request: jsonrpc must be '2.0'")
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            return error_response(req_id, -32600, "Invalid Request: method must be a non-empty string")
        params = msg.get("params", {})
        if not has_id:
            return None  # notifications never get a response (e.g. notifications/initialized)
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return error_response(req_id, -32602, "Invalid params: params must be an object")
        try:
            result = self._dispatch(method, params)
        except JsonRpcError as exc:
            return error_response(req_id, exc.code, exc.message, exc.data)
        except Exception as exc:  # pragma: no cover - defensive
            log_err(f"internal error handling {method!r}: {exc!r}")
            return error_response(req_id, -32603, f"Internal error: {exc}")
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _dispatch(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
            return {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.name, "version": self.version, "title": self.title},
                "instructions": self.instructions,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [self.tools[n].describe() for n in self.tool_order]}
        if method == "tools/call":
            return self._call_tool(params)
        raise JsonRpcError(-32601, f"Method not found: {method}")

    # ------------------------------------------------------------------ tools/call
    def invoke_tool(self, name: str, raw_args: Any) -> Dict[str, Any]:
        """Run one tool (with validation + audit) and return the MCP tool-result object."""
        if not isinstance(name, str) or not name:
            raise JsonRpcError(-32602, "Invalid params: tool 'name' is required")
        tool = self.tools.get(name)
        if tool is None:
            raise JsonRpcError(-32602, f"Invalid params: unknown tool {name!r}; available: {self.tool_order}")
        args = validate_args(tool.input_schema, raw_args if raw_args is not None else {})
        warnings: List[str] = []
        try:
            result: ToolResult = tool.handler(args)
        except JsonRpcError:
            raise
        except (ToolInputError, SecurityError) as exc:
            err = {"code": exc.code, "message": exc.message}
            if getattr(exc, "hint", None):
                err["hint"] = exc.hint
            payload: Dict[str, Any] = {"ok": False, "tool": name, "error": err}
            record = self._append_audit(tool=name, args=args, audit={}, payload=payload, is_error=True, error=err, warnings=[])
            self._inject_audit(payload, record, warnings)
            return self._tool_response(payload, is_error=True)
        except Exception as exc:  # pragma: no cover - defensive: keep the server alive
            log_err(f"tool {name} failed: {exc!r}")
            err = {"code": "INTERNAL_ERROR", "message": f"internal error in {name}: {exc}"}
            payload = {"ok": False, "tool": name, "error": err}
            record = self._append_audit(tool=name, args=args, audit={}, payload=payload, is_error=True, error=err, warnings=[])
            self._inject_audit(payload, record, warnings)
            return self._tool_response(payload, is_error=True)

        payload = sanitize(result.payload)
        if not isinstance(payload, dict):
            payload = {"ok": True, "result": payload}
        warnings = list(result.warnings or []) + list(payload.get("warnings") or [])
        # de-duplicate while keeping order
        warnings = list(dict.fromkeys(warnings))
        if "warnings" in payload:
            payload["warnings"] = warnings
        flags = list((result.audit or {}).get("flags") or [])
        record = self._append_audit(tool=name, args=args, audit=result.audit or {}, payload=payload,
                                    is_error=result.is_error, error=result.error, warnings=warnings)
        self._inject_audit(payload, record, warnings)
        if record is None and self.audit is not None and not self.audit.enabled and self.audit.error:
            payload.setdefault("warnings", warnings + [f"audit log unavailable: {self.audit.error}"])
        return self._tool_response(payload, is_error=result.is_error)

    def _append_audit(self, *, tool: str, args: Dict[str, Any], audit: Dict[str, Any], payload: Dict[str, Any],
                      is_error: bool, error: Optional[Dict[str, Any]], warnings: List[str]) -> Optional[Dict[str, Any]]:
        if self.audit is None or not self.audit.enabled:
            return None
        return self.audit.append(
            tool=tool, arguments=args, inputs=audit.get("inputs"), sensor=audit.get("sensor"),
            result=payload, summary=audit.get("summary"), warnings=warnings, flags=audit.get("flags"),
            is_error=is_error, error=error)

    @staticmethod
    def _inject_audit(payload: Dict[str, Any], record: Optional[Dict[str, Any]], warnings: List[str]) -> None:
        block: Dict[str, Any] = {"logged": record is not None}
        if record is not None:
            block.update({"run_id": record["run_id"], "seq": record["seq"], "record_hash": record["record_hash"],
                          "hash_chain": "sha256(prev_hash + record)", "ts": record["ts"]})
        payload["audit"] = block
        if warnings:
            payload["warnings"] = warnings

    @staticmethod
    def _tool_response(payload: Dict[str, Any], *, is_error: bool) -> Dict[str, Any]:
        text = dumps_pretty(payload)
        return {"content": [{"type": "text", "text": text}], "structuredContent": payload, "isError": bool(is_error)}

    def _call_tool(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self.invoke_tool(params.get("name"), params.get("arguments"))

    # ------------------------------------------------------------------ stdio loop
    def serve_stdio(self, stdin: Optional[BinaryIO] = None, stdout: Optional[BinaryIO] = None) -> int:
        stdin = stdin if stdin is not None else sys.stdin.buffer
        stdout = stdout if stdout is not None else sys.stdout.buffer
        while True:
            msg = read_message(stdin)
            if msg is EOF:
                return 0
            if msg is PARSE_ERROR:
                write_message(stdout, error_response(None, -32700, "Parse error: invalid JSON"))
                continue
            if msg is OVERSIZED:
                write_message(stdout, error_response(None, -32600, "Invalid Request: message exceeds the maximum size"))
                continue
            response = self.handle(msg)
            if response is not None:
                write_message(stdout, response)


# --------------------------------------------------------------------------- assembly
def build_server(tools: MetrologyTools, *, audit: Optional[AuditLog] = None) -> McpServer:
    """Bind the schemas/descriptions to the ``MetrologyTools`` handler methods."""
    handler_names = {
        "metrology_list_sensors": "list_sensors",
        "metrology_compute_gsd": "compute_gsd",
        "metrology_plan_flight": "plan_flight",
        "metrology_measure_crack": "measure_crack",
        "metrology_generate_gauge": "generate_gauge",
        "metrology_explain_uncertainty": "explain_uncertainty",
    }
    metas = {m["name"]: m for m in TOOL_META}
    tool_list: List[Tool] = []
    for name in handler_names:
        meta = metas[name]
        tool_list.append(Tool(
            name=name, title=meta["title"], description=meta["description"], input_schema=TOOL_SCHEMAS[name],
            handler=getattr(tools, handler_names[name]), read_only=meta["read_only"], destructive=meta["destructive"],
            idempotent=meta["idempotent"], open_world=meta["open_world"],
        ))
    return McpServer(tool_list, audit=audit)


def tool_descriptions() -> List[Dict[str, Any]]:
    """Static ``tools/list`` payload (no handlers needed) for ``metrology-mcp list-tools``."""
    metas = {m["name"]: m for m in TOOL_META}
    out: List[Dict[str, Any]] = []
    for name, schema in TOOL_SCHEMAS.items():
        m = metas[name]
        out.append({
            "name": name, "title": m["title"], "description": m["description"], "inputSchema": schema,
            "annotations": {"title": m["title"], "readOnlyHint": m["read_only"], "destructiveHint": m["destructive"],
                            "idempotentHint": m["idempotent"], "openWorldHint": m["open_world"]},
        })
    return out


def read_tool_call_from_stdin(server: McpServer, stdin: BinaryIO, stdout: BinaryIO) -> int:  # pragma: no cover
    """Compatibility helper: process exactly one JSON-RPC line (used by tests/tools)."""
    msg = read_message(stdin)
    if msg is EOF:
        return 0
    if msg is PARSE_ERROR:
        write_message(stdout, error_response(None, -32700, "Parse error: invalid JSON"))
        return 1
    if msg is OVERSIZED:
        write_message(stdout, error_response(None, -32600, "Invalid Request: message exceeds the maximum size"))
        return 1
    resp = server.handle(msg)
    if resp is not None:
        write_message(stdout, resp)
    return 0
