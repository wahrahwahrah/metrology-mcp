"""CLI: call / list-tools / selftest / audit, and the real stdio server over a subprocess."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from metrology_mcp.cli import main

ROOT = Path(__file__).resolve().parents[1]


def _run(capsys, argv):
    rc = main(argv)
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_list_tools_cli(capsys):
    rc, out, err = _run(capsys, ["list-tools"])
    assert rc == 0
    d = json.loads(out)
    assert d["server"]["name"] == "metrology-mcp" and len(d["tools"]) == 6
    assert d["tools"][3]["name"] == "metrology_measure_crack"


def test_call_cli_and_audit_commands(tmp_path, capsys):
    data = tmp_path / "data"
    data.mkdir()
    log = tmp_path / "audit.jsonl"
    common = ["--allow-root", str(data), "--output-root", str(tmp_path / "out"), "--audit-log", str(log)]
    rc, out, err = _run(capsys, ["call", "metrology_compute_gsd", "--args",
                                 json.dumps({"camera": "dji_m4e_tele", "distance_m": 10}), *common])
    assert rc == 0 and err == ""
    payload = json.loads(out)
    assert payload["ok"] is True and payload["gsd"]["nadir_mm_per_px"] > 0
    run_id = payload["audit"]["run_id"]
    assert log.exists()
    # args file
    args_file = tmp_path / "args.json"
    args_file.write_text(json.dumps({"width_mm": 0.3, "grade": "B", "camera": "dji_m4e_tele"}), encoding="utf-8")
    rc, out, err = _run(capsys, ["call", "metrology_plan_flight", "--args-file", str(args_file), *common])
    assert rc == 0
    p2 = json.loads(out)
    assert p2["ok"] is True and len(p2["plans"]) == 1 and p2["recommendation"]["camera"] == "dji_m4e_tele"
    # audit verify / show / tail
    rc, out, err = _run(capsys, ["audit", "verify", "--log", str(log)])
    assert rc == 0
    ver = json.loads(out)
    assert ver["ok"] is True and ver["records"] == 2
    rc, out, _ = _run(capsys, ["audit", "show", run_id, "--log", str(log)])
    assert rc == 0 and json.loads(out)["run_id"] == run_id
    rc, out, _ = _run(capsys, ["audit", "show", "ffffffffffffffff", "--log", str(log)])
    assert rc == 1 and json.loads(out)["ok"] is False
    rc, out, _ = _run(capsys, ["audit", "tail", "-n", "1", "--log", str(log)])
    d = json.loads(out)
    assert rc == 0 and d["count"] == 1 and d["records"][0]["tool"] == "metrology_plan_flight"


def test_call_cli_errors(tmp_path, capsys):
    data = tmp_path / "data"
    data.mkdir()
    common = ["--allow-root", str(data), "--output-root", str(tmp_path / "out"), "--audit-log", str(tmp_path / "a.jsonl")]
    rc, out, err = _run(capsys, ["call", "metrology_compute_gsd", "--args", "{bad json", *common])
    assert rc == 2 and "--args is not valid JSON" in err
    rc, out, err = _run(capsys, ["call", "metrology_compute_gsd", "--args", "[1,2]", *common])
    assert rc == 2 and "JSON object" in err
    rc, out, err = _run(capsys, ["call", "metrology_compute_gsd", "--args-file", str(tmp_path / "missing.json"), *common])
    assert rc == 2
    # domain error -> exit 1 with a JSON error payload on stdout
    rc, out, err = _run(capsys, ["call", "metrology_compute_gsd", "--args", json.dumps({"camera": "nope", "distance_m": 5}), *common])
    assert rc == 1
    p = json.loads(out)
    assert p["ok"] is False and p["error"]["code"] == "UNKNOWN_CAMERA"
    # security error -> exit 1
    rc, out, err = _run(capsys, ["call", "metrology_measure_crack", "--args", json.dumps({"image_path": "/etc/passwd"}), *common])
    assert rc == 1 and json.loads(out)["error"]["code"] == "PATH_NOT_ALLOWED"
    # unknown tool -> exit 2 (JSON-RPC invalid params)
    rc, out, err = _run(capsys, ["call", "metrology_nope", "--args", "{}", *common])
    assert rc == 2
    # nonexistent allow-root -> exit 2
    rc, out, err = _run(capsys, ["call", "metrology_list_sensors", "--args", "{}", "--allow-root", str(tmp_path / "nope")])
    assert rc == 2 and "allowed root does not exist" in err


def test_audit_verify_detects_tampering_cli(tmp_path, capsys):
    log = tmp_path / "audit.jsonl"
    rc, _, _ = _run(capsys, ["call", "metrology_list_sensors", "--args", "{}", "--allow-root", str(tmp_path), "--audit-log", str(log)])
    assert rc == 0
    _run(capsys, ["call", "metrology_list_sensors", "--args", "{}", "--allow-root", str(tmp_path), "--audit-log", str(log)])
    rc, out, _ = _run(capsys, ["audit", "verify", "--log", str(log)])
    assert rc == 0 and json.loads(out)["ok"] is True
    lines = log.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[0])
    rec["summary"]["cameras"] = ["tampered"]
    lines[0] = json.dumps(rec, separators=(",", ":"))
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    rc, out, _ = _run(capsys, ["audit", "verify", "--log", str(log)])
    assert rc == 1 and json.loads(out)["ok"] is False and json.loads(out)["broken_at"] == 1


def test_no_audit_flag(tmp_path, capsys):
    log = tmp_path / "audit.jsonl"
    rc, out, _ = _run(capsys, ["call", "metrology_list_sensors", "--args", "{}", "--allow-root", str(tmp_path),
                               "--audit-log", str(log), "--no-audit"])
    assert rc == 0 and json.loads(out)["audit"]["logged"] is False and not log.exists()


def test_global_options_before_subcommand(tmp_path, capsys):
    log = tmp_path / "audit.jsonl"
    rc, out, err = _run(capsys, ["--allow-root", str(tmp_path), "--audit-log", str(log), "call", "metrology_list_sensors", "--args", "{}"])
    assert rc == 0 and json.loads(out)["audit"]["logged"] is True and log.exists()


def test_selftest_cli(capsys):
    rc, out, err = _run(capsys, ["selftest"])
    d = json.loads(out)
    assert rc == 0 and d["ok"] is True and d["checks_passed"] == d["checks_total"] >= 9
    names = [c["check"] for c in d["checks"]]
    assert any("guardrail" in n for n in names) and any("audit hash chain" in n for n in names)


def test_version_and_no_command(capsys):
    with pytest.raises(SystemExit) as ei:
        main(["--version"])
    assert ei.value.code == 0
    assert "metrology-mcp 0.1.0" in capsys.readouterr().out
    assert main([]) == 2


def test_selftest_keep_flag(capsys):
    rc, out, _ = _run(capsys, ["selftest", "--keep"])
    d = json.loads(out)
    sandbox = Path(d["sandbox"])
    assert rc == 0 and sandbox.is_dir() and (sandbox / "audit.jsonl").exists()
    import shutil

    shutil.rmtree(sandbox, ignore_errors=True)


# --------------------------------------------------------------------------- subprocess stdio integration
class _Client:
    def __init__(self, cmd):
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        self._id = 0

    def request(self, method, params=None):
        self._id += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        assert line, self.proc.stderr.read()
        resp = json.loads(line)
        assert "error" not in resp, resp
        return resp["result"]

    def notify(self, method):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.proc.stdin.flush()

    def call(self, name, arguments):
        res = self.request("tools/call", {"name": name, "arguments": arguments})
        return res["structuredContent"], res["isError"]


def test_serve_subprocess_round_trip(tmp_path, patch_images):
    data = tmp_path / "data"
    out = tmp_path / "out"
    data.mkdir()
    log = tmp_path / "audit.jsonl"
    import shutil

    shutil.copy(patch_images["good"], data / "good_0p6mm.png")
    cmd = [sys.executable, "-m", "metrology_mcp", "serve", "--allow-root", str(data), "--output-root", str(out),
           "--audit-log", str(log), "--verbose"]
    c = _Client(cmd)
    init = c.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1"}})
    assert init["serverInfo"]["name"] == "metrology-mcp"
    c.notify("notifications/initialized")
    tools = c.request("tools/list")
    assert len(tools["tools"]) == 6
    r, err = c.call("metrology_list_sensors", {"include_notes": False})
    assert not err and r["count"] == 6
    r, err = c.call("metrology_compute_gsd", {"camera": "dji_m4e_tele", "distance_m": 10, "target_width_mm": 0.3})
    assert not err and r["grade"]["grade"] == "B"
    r, err = c.call("metrology_generate_gauge", {"output_path": str(out / "g.svg")})
    assert not err and Path(r["output_path"]).exists()
    r, err = c.call("metrology_measure_crack", {"image_path": "good_0p6mm.png", "gsd_mm": 0.3, "sigma_px": 0.85})
    assert not err and r["n_cracks_found"] == 1 and r["cracks"][0]["reportable"] is True
    run_id = r["audit"]["run_id"]
    r, err = c.call("metrology_explain_uncertainty", {"run_id": run_id})
    assert not err and r["reportable"] is True and r["source"]["run_id"] == run_id
    # sandbox error comes back as an isError tool result, the server stays alive
    r, err = c.call("metrology_measure_crack", {"image_path": str(tmp_path / "outside.png")})
    assert err is True and r["error"]["code"] == "PATH_NOT_ALLOWED"
    r, err = c.call("metrology_list_sensors", {})
    assert not err and r["count"] == 6
    c.proc.stdin.close()
    rc = c.proc.wait(timeout=15)
    stderr = c.proc.stderr.read()
    assert rc == 0
    assert "serving MCP over stdio" in stderr
    # audit log from the real server verifies
    ver = subprocess.run([sys.executable, "-m", "metrology_mcp", "audit", "verify", "--log", str(log)], capture_output=True, text=True)
    assert ver.returncode == 0
    v = json.loads(ver.stdout)
    assert v["ok"] is True and v["records"] == 7
