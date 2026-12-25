#!/usr/bin/env python3
"""Minimal MCP stdio client demo for metrology-mcp.

Spawns ``python -m metrology_mcp serve``, performs the MCP handshake over
newline-delimited JSON-RPC and walks through the full workflow:

    initialize -> notifications/initialized -> tools/list
    -> metrology_list_sensors -> metrology_compute_gsd -> metrology_plan_flight
    -> metrology_generate_gauge -> metrology_measure_crack -> metrology_explain_uncertainty(run_id)

Run:
    python examples/client_demo.py                 # creates a synthetic 160x160 crack patch in a temp sandbox
    python examples/client_demo.py --image my.png --gsd 0.3 --sigma 0.85
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


class StdioClient:
    def __init__(self, cmd: list[str]):
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        self._id = 0

    def request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            err = self.proc.stderr.read()
            raise RuntimeError(f"server closed the connection: {err}")
        resp = json.loads(line)
        if "error" in resp:
            raise RuntimeError(f"JSON-RPC error for {method}: {resp['error']}")
        return resp["result"]

    def notify(self, method: str, params: dict | None = None) -> None:
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}) + "\n")
        self.proc.stdin.flush()

    def call(self, name: str, arguments: dict) -> dict:
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        return result["structuredContent"]

    def close(self) -> None:
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default=None, help="crack image (optional; a synthetic patch is rendered when omitted)")
    ap.add_argument("--gsd", type=float, default=0.3, help="GSD in mm/px for the synthetic patch / measurement")
    ap.add_argument("--sigma", type=float, default=0.85, help="PSF sigma px for the synthetic patch / measurement")
    ap.add_argument("--keep", action="store_true", help="keep the sandbox directory")
    args = ap.parse_args()

    tmp_ctx = tempfile.TemporaryDirectory(prefix="metrology-mcp-demo-")
    tmp = Path(tmp_ctx.name)
    data_dir = tmp / "data"
    out_dir = tmp / "out"
    data_dir.mkdir()
    out_dir.mkdir()

    if args.image:
        image_path = Path(args.image).resolve()
        allow_root = image_path.parent
    else:
        from ortho_crack_metrology.synthetic import RenderSpec, render
        from PIL import Image

        img, truth = render(RenderSpec(size_px=160, gsd_mm=args.gsd, sigma_blur_px=0.45, width_mm=0.6, seed=3, material="concrete"))
        image_path = data_dir / "crack_0p6mm.png"
        Image.fromarray(img).save(image_path)
        allow_root = data_dir
        print(f"synthetic patch: {image_path}  (true width {truth['width_true_mm']} mm = {truth['width_true_px_native']:.2f} px)")

    cmd = [sys.executable, "-m", "metrology_mcp", "serve",
           "--allow-root", str(allow_root), "--output-root", str(out_dir),
           "--audit-log", str(tmp / "audit.jsonl")]
    client = StdioClient(cmd)
    try:
        init = client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                              "clientInfo": {"name": "client_demo", "version": "0.1.0"}})
        print(f"initialize: {init['serverInfo']['name']} {init['serverInfo']['version']} protocol {init['protocolVersion']}")
        client.notify("notifications/initialized")
        tools = client.request("tools/list")
        print(f"tools/list: {len(tools['tools'])} tools -> {', '.join(t['name'] for t in tools['tools'])}")

        r = client.call("metrology_list_sensors", {})
        print(f"\nlist_sensors: {r['count']} modules")
        for s in r["sensors"][:3]:
            print(f"  {s['key']:22s} derived fields: {s['derived_fields']}")

        r = client.call("metrology_compute_gsd", {"camera": "dji_m4e_tele", "distance_m": 10, "speed_mps": 1.0, "exposure_s": 0.001, "target_width_mm": 0.3})
        print(f"\ncompute_gsd: GSD {r['gsd']['nadir_mm_per_px']} mm/px, sigma {r['psf']['sigma_total_px']} px, FWHM {r['psf']['fwhm_px']} px; "
              f"0.3 mm -> {r['grade']['width_px']} px grade {r['grade']['grade']}")

        r = client.call("metrology_plan_flight", {"width_mm": 0.3, "grade": "B", "speed_mps": 1.0})
        print(f"\nplan_flight: {r['recommendation']['summary'] if r.get('recommendation') else 'no feasible camera'}")

        r = client.call("metrology_generate_gauge", {"widths_mm": [0.3, 0.5, 1.0], "output_path": str(out_dir / "gauge.svg")})
        print(f"\ngenerate_gauge: {r['output_path']} ({r['bytes']} bytes)")

        r = client.call("metrology_measure_crack", {"image_path": str(image_path), "gsd_mm": args.gsd, "sigma_px": args.sigma,
                                                      "material": "concrete", "overlay_path": str(out_dir / "overlay.png")})
        print(f"\nmeasure_crack: {r['n_cracks_found']} crack(s); guardrail flags {r['guardrail']['flags']}")
        for c in r["cracks"]:
            if c.get("reportable"):
                print(f"  #{c['index']} grade {c['grade']}: {c['width_mm']:.3f} mm (95% CI {c['ci_low_mm']:.3f}-{c['ci_high_mm']:.3f}), naive {c['width_mm_naive']:.3f} mm")
            else:
                print(f"  #{c['index']} BLOCKED ({c['blocked_reasons']}): {c['message'][:110]}...")
        run_id = r["audit"]["run_id"]
        print(f"  audit run_id: {run_id}  overlay: {r['overlay_png']}")

        ex = client.call("metrology_explain_uncertainty", {"run_id": run_id})
        print(f"\nexplain_uncertainty(run_id={run_id}): {ex['headline']}")
        for a in ex.get("recommended_actions", [])[:3]:
            print(f"  action: {a}")
        for d in ex.get("do_not_claim", [])[:2]:
            print(f"  do not claim: {d}")
    finally:
        client.close()
        if args.keep:
            print(f"\nsandbox kept at {tmp}")
        else:
            tmp_ctx.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
