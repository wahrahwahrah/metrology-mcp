"""Command line entry point for ``metrology-mcp``.

Commands::

    metrology-mcp serve                         # MCP stdio server (JSON-RPC 2.0)
    metrology-mcp call TOOL --args '{...}'      # invoke one tool once (same validation + audit as the server)
    metrology-mcp call TOOL --args-file a.json
    metrology-mcp list-tools                    # print the tool catalog (JSON)
    metrology-mcp selftest [--keep]             # end-to-end sanity run in a temporary sandbox
    metrology-mcp audit verify [--log PATH]     # verify the hash chain of audit.jsonl
    metrology-mcp audit tail [-n 10]            # show the last records
    metrology-mcp audit show RUN_ID             # show one record

Global options (before or after the command): ``--allow-root DIR`` (repeatable;
inputs must be below these roots, default: current directory), ``--output-root
DIR`` (repeatable; generated files, default: first allowed root), ``--audit-log
PATH`` (default: $METROLOGY_MCP_AUDIT_LOG or ~/.metrology-mcp/audit.jsonl),
``--no-audit``, ``--max-input-mb N``.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import SERVER_NAME, SERVER_TITLE, __version__
from .audit import AuditLog
from .jsonrpc import dumps_pretty, dumps_strict, sanitize
from .security import SecurityPolicy
from .server import build_server, tool_descriptions
from .tools import MetrologyTools


# --------------------------------------------------------------------------- config resolution
def _add_common(parser: argparse.ArgumentParser, suffix: str = "") -> None:
    g = parser.add_argument_group("sandbox / audit options")
    g.add_argument("--allow-root", action="append", default=None, dest="allow_root" + suffix, metavar="DIR",
                   help="directory allowed for input files (repeatable; default: current working directory)")
    g.add_argument("--output-root", action="append", default=None, dest="output_root" + suffix, metavar="DIR",
                   help="directory allowed for generated files (repeatable; default: first --allow-root)")
    g.add_argument("--audit-log", default=None, dest="audit_log" + suffix, metavar="PATH",
                   help="audit.jsonl path (default: $METROLOGY_MCP_AUDIT_LOG or ~/.metrology-mcp/audit.jsonl)")
    g.add_argument("--no-audit", action="store_true", default=None, dest="no_audit" + suffix,
                   help="disable the audit log (not recommended for safety reports)")
    g.add_argument("--max-input-mb", type=float, default=None, dest="max_input_mb" + suffix,
                   help="maximum input file size in MB (default 80)")


def _pick(args: argparse.Namespace, name: str, default: Any = None) -> Any:
    sub = getattr(args, name + "_sub", None)
    main = getattr(args, name, None)
    if sub not in (None, [], False):
        return sub
    if main not in (None, [], False):
        return main
    return default


def default_audit_path() -> Path:
    env = os.environ.get("METROLOGY_MCP_AUDIT_LOG")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".metrology-mcp" / "audit.jsonl"


def build_runtime(args: argparse.Namespace, *, base_dir: Optional[Path] = None):
    """Create (policy, audit, tools, server) from parsed CLI options."""
    allow = _pick(args, "allow_root")
    out = _pick(args, "output_root")
    max_mb = _pick(args, "max_input_mb")
    kwargs: Dict[str, Any] = {}
    if max_mb is not None:
        kwargs["max_input_bytes"] = int(float(max_mb) * 1024 * 1024)
    policy = SecurityPolicy.from_args(allow, out, base_dir=base_dir or Path.cwd(), **kwargs)
    no_audit = bool(_pick(args, "no_audit", False))
    log_path = _pick(args, "audit_log") or str(default_audit_path())
    audit = AuditLog(log_path, enabled=not no_audit)
    tools = MetrologyTools(policy, audit=audit)
    server = build_server(tools, audit=audit)
    return policy, audit, tools, server


# --------------------------------------------------------------------------- commands
def cmd_serve(args: argparse.Namespace) -> int:
    policy, audit, _tools, server = build_runtime(args)
    if getattr(args, "verbose", False):
        print(f"[{SERVER_NAME}] {__version__} serving MCP over stdio; allow_roots={policy.describe()['allow_roots']} "
              f"output_roots={policy.describe()['output_roots']} audit={audit.path if audit.enabled else 'disabled'}",
              file=sys.stderr, flush=True)
    return server.serve_stdio()


def cmd_call(args: argparse.Namespace) -> int:
    if args.args_file:
        try:
            raw = Path(args.args_file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"error: cannot read --args-file: {exc}", file=sys.stderr)
            return 2
    else:
        raw = args.args if args.args is not None else "{}"
    try:
        tool_args = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as exc:
        print(f"error: --args is not valid JSON: {exc}", file=sys.stderr)
        return 2
    if not isinstance(tool_args, dict):
        print("error: --args must be a JSON object", file=sys.stderr)
        return 2
    try:
        _policy, _audit, _tools, server = build_runtime(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        response = server.invoke_tool(args.tool, tool_args)
    except Exception as exc:  # JsonRpcError or unexpected
        print(f"error: {exc}", file=sys.stderr)
        return 2
    payload = response.get("structuredContent")
    print(dumps_pretty(payload if payload is not None else {"content": response.get("content")}))
    return 1 if response.get("isError") else 0


def cmd_list_tools(args: argparse.Namespace) -> int:
    print(dumps_pretty({"server": {"name": SERVER_NAME, "title": SERVER_TITLE, "version": __version__},
                        "tools": tool_descriptions()}))
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    path = args.log or _pick(args, "audit_log") or str(default_audit_path())
    log = AuditLog(path)
    if args.audit_cmd == "verify":
        res = log.verify()
        print(dumps_pretty(res))
        return 0 if res.get("ok") else 1
    if args.audit_cmd == "tail":
        recs = log.tail(int(args.n))
        print(dumps_pretty({"path": str(log.path), "count": len(recs), "records": recs}))
        return 0
    if args.audit_cmd == "show":
        rec = log.lookup(args.run_id)
        if rec is None:
            print(dumps_pretty({"ok": False, "error": f"no audit record for run_id {args.run_id!r}", "path": str(log.path)}))
            return 1
        print(dumps_pretty(rec))
        return 0
    return 2


def cmd_selftest(args: argparse.Namespace) -> int:
    """End-to-end sanity run in a temporary sandbox (sensors, GSD, plan, gauge, measure, guardrail, explain, audit)."""
    tmp = Path(tempfile.mkdtemp(prefix="metrology-mcp-selftest-"))
    checks: List[Dict[str, Any]] = []

    def check(name: str, ok: bool, detail: Any = None) -> bool:
        checks.append({"check": name, "ok": bool(ok), **({"detail": detail} if detail is not None else {})})
        return bool(ok)

    try:
        policy = SecurityPolicy.from_args([tmp], [tmp / "out"])
        audit = AuditLog(tmp / "audit.jsonl")
        tools = MetrologyTools(policy, audit=audit)
        server = build_server(tools, audit=audit)

        def call(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
            resp = server.invoke_tool(name, arguments)
            return resp["structuredContent"]

        # 1 sensors
        r = call("metrology_list_sensors", {})
        check("list_sensors: 6 modules, official/derived split", r.get("count") == 6 and all("derived_fields" in s for s in r.get("sensors", [])),
              {"count": r.get("count")})
        # 2 gsd
        r = call("metrology_compute_gsd", {"camera": "dji_m4e_tele", "distance_m": 10, "speed_mps": 1.0, "exposure_s": 0.001, "target_width_mm": 0.3})
        grade = (r.get("grade") or {})
        check("compute_gsd: finite GSD/PSF + grade for 0.3 mm", bool(r.get("ok")) and r["gsd"]["nadir_mm_per_px"] > 0 and grade.get("grade") in ("A", "B", "C", "UNRESOLVABLE"),
              {"gsd_mm": (r.get("gsd") or {}).get("nadir_mm_per_px"), "grade": grade.get("grade")})
        # 3 plan
        r = call("metrology_plan_flight", {"width_mm": 0.3, "grade": "B", "speed_mps": 1.0})
        check("plan_flight: recommendation present", bool(r.get("ok")) and r.get("recommendation") is not None,
              {"recommendation": (r.get("recommendation") or {}).get("summary")})
        # 4 gauge
        r = call("metrology_generate_gauge", {"widths_mm": [0.3, 0.5, 1.0], "output_path": str(tmp / "out" / "gauge.svg")})
        check("generate_gauge: SVG written", bool(r.get("ok")) and Path(r["output_path"]).exists() and "<svg" in (r.get("svg") or ""),
              {"path": r.get("output_path")})
        # 5 good patch (grade B, reportable)
        from ortho_crack_metrology.synthetic import RenderSpec, render

        img, _truth = render(RenderSpec(size_px=160, gsd_mm=0.3, sigma_blur_px=0.45, width_mm=0.6, seed=3, material="concrete"))
        from PIL import Image

        good = tmp / "patch_0p6mm.png"
        Image.fromarray(img).save(good)
        r = call("metrology_measure_crack", {"image_path": str(good), "gsd_mm": 0.3, "sigma_px": 0.85, "material": "concrete",
                                              "overlay_path": str(tmp / "out" / "good_overlay.png")})
        cracks = r.get("cracks") or []
        c0 = cracks[0] if cracks else {}
        ok_measure = bool(r.get("ok")) and c0.get("reportable") is True and c0.get("grade") == "B" and isinstance(c0.get("width_mm"), float) \
            and abs(c0["width_mm"] - 0.6) < 0.25 and Path(str(r.get("overlay_png"))).exists()
        check("measure_crack: 0.6 mm synthetic crack -> reportable grade B with CI + overlay", ok_measure,
              {"width_mm": c0.get("width_mm"), "ci95_mm": c0.get("ci95_mm"), "grade": c0.get("grade")})
        run_id = (r.get("audit") or {}).get("run_id")
        # 6 blocked patch (sub-Nyquist grade C)
        img2, _ = render(RenderSpec(size_px=160, gsd_mm=0.3, sigma_blur_px=1.2, width_mm=0.3, seed=5, material="steel", noise_lin=0.03))
        tiny = tmp / "patch_subnyquist.png"
        Image.fromarray(img2).save(tiny)
        r2 = call("metrology_measure_crack", {"image_path": str(tiny), "gsd_mm": 0.3, "sigma_px": 1.6, "material": "steel"})
        c = (r2.get("cracks") or [{}])[0]
        ok_block = bool(r2.get("ok")) and c.get("reportable") is False and c.get("blocked") is True and c.get("width_mm") is None \
            and c.get("width_mm_naive") is None and r2.get("reshoot_plan") is not None and "SUB_NYQUIST" in (r2.get("guardrail") or {}).get("flags", [])
        check("guardrail: sub-Nyquist crack withheld (no mm) + re-shoot plan attached", ok_block,
              {"grade": c.get("grade"), "observed_width_px": c.get("observed_width_px"), "flags": c.get("flags")})
        # 7 explain via run_id
        r3 = call("metrology_explain_uncertainty", {"run_id": run_id}) if run_id else {}
        ok_explain = bool(r3.get("ok")) and r3.get("reportable") is True and "do_not_claim" in r3 and r3.get("uncertainty_budget") is not None
        check("explain_uncertainty(run_id): evidence + budget + do_not_claim", ok_explain,
              {"grade": r3.get("grade"), "headline": r3.get("headline")})
        # 8 sandbox
        r4 = call("metrology_measure_crack", {"image_path": "/etc/passwd"})
        check("path sandbox rejects files outside the allowed root", r4.get("ok") is False and (r4.get("error") or {}).get("code") == "PATH_NOT_ALLOWED",
              {"error": (r4.get("error") or {}).get("code")})
        # 9 audit chain
        ver = audit.verify()
        check("audit hash chain verifies", bool(ver.get("ok")) and ver.get("records", 0) >= 8, {"records": ver.get("records"), "last_hash": (ver.get("last_hash") or "")[:16]})

        failed = [c for c in checks if not c["ok"]]
        summary = {"ok": not failed, "server": {"name": SERVER_NAME, "version": __version__},
                   "checks_total": len(checks), "checks_passed": len(checks) - len(failed), "failed": failed, "checks": checks,
                   "sandbox": str(tmp) if args.keep else "(removed)",
                   "note": "measurements ran on procedurally rendered synthetic patches — this is not a field validation"}
        print(dumps_pretty(summary))
        return 0 if not failed else 1
    finally:
        if not args.keep:
            shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="metrology-mcp",
        description="metrology-mcp — MCP stdio server (JSON-RPC 2.0) and CLI over ortho-crack-metrology: "
                    "drone camera GSD/PSF, crack-inspection flight planning, image crack-width metrology with a "
                    "sub-Nyquist guardrail, calibration gauges, uncertainty explanations and a hash-chained audit log.")
    p.add_argument("--version", action="version", version=f"metrology-mcp {__version__} (ortho-crack-metrology)")
    _add_common(p)
    sub = p.add_subparsers(dest="cmd", metavar="command")

    s = sub.add_parser("serve", help="run the MCP stdio server (for Claude Desktop / Claude Code / Cursor / Grok)")
    _add_common(s, "_sub")
    s.add_argument("--verbose", action="store_true", help="print startup info to stderr")
    s.set_defaults(func=cmd_serve)

    c = sub.add_parser("call", help="invoke one tool once (same validation, guardrail and audit as the server)")
    c.add_argument("tool")
    c.add_argument("--args", default=None, help="JSON object of tool arguments")
    c.add_argument("--args-file", default=None, help="read the JSON arguments from a file")
    _add_common(c, "_sub")
    c.set_defaults(func=cmd_call)

    lt = sub.add_parser("list-tools", help="print the tool catalog (JSON)")
    lt.set_defaults(func=cmd_list_tools)

    st = sub.add_parser("selftest", help="end-to-end sanity run in a temporary sandbox")
    st.add_argument("--keep", action="store_true", help="keep the sandbox directory")
    st.set_defaults(func=cmd_selftest)

    a = sub.add_parser("audit", help="inspect / verify the audit log")
    a.add_argument("audit_cmd", choices=["verify", "tail", "show"])
    a.add_argument("run_id", nargs="?", help="run_id (for 'audit show')")
    a.add_argument("--log", default=None, help="audit.jsonl path")
    a.add_argument("-n", type=int, default=10, help="number of records for 'audit tail'")
    _add_common(a, "_sub")
    a.set_defaults(func=cmd_audit)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    try:
        return int(args.func(args))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:  # pragma: no cover
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
