"""Shared fixtures: synthetic crack patches and a sandboxed server environment."""
from __future__ import annotations

import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from ortho_crack_metrology.synthetic import RenderSpec, render

from metrology_mcp.audit import AuditLog
from metrology_mcp.security import SecurityPolicy
from metrology_mcp.server import build_server
from metrology_mcp.tools import MetrologyTools

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def patch_images(tmp_path_factory):
    """Synthetic patches rendered once per test session (deterministic seeds):

    * good_0p6mm.png — 0.6 mm concrete crack at 0.3 mm/px = 2.0 px → grade B, reportable
    * subnyquist.png — 0.3 mm steel crack, heavy blur + noise → grade C, ~0.8 px → guardrail blocks it
    * blank.png      — uniform grey, no crack
    """
    d = tmp_path_factory.mktemp("patches")
    good, good_truth = render(RenderSpec(size_px=160, gsd_mm=0.3, sigma_blur_px=0.45, width_mm=0.6, seed=3, material="concrete"))
    Image.fromarray(good).save(d / "good_0p6mm.png")
    sub, sub_truth = render(RenderSpec(size_px=160, gsd_mm=0.3, sigma_blur_px=1.2, width_mm=0.3, seed=5, material="steel", noise_lin=0.03))
    Image.fromarray(sub).save(d / "subnyquist.png")
    Image.new("RGB", (64, 64), (128, 128, 128)).save(d / "blank.png")
    return {"dir": d, "good": d / "good_0p6mm.png", "sub": d / "subnyquist.png", "blank": d / "blank.png",
            "good_truth": good_truth, "sub_truth": sub_truth}


@pytest.fixture
def env(tmp_path, patch_images):
    """Sandboxed tools + server with data/ (inputs), out/ (outputs) and an audit log."""
    data = tmp_path / "data"
    out = tmp_path / "out"
    data.mkdir()
    out.mkdir()
    for key in ("good", "sub", "blank"):
        shutil.copy(patch_images[key], data / patch_images[key].name)
    (data / "notes.txt").write_text("not an image", encoding="utf-8")
    (data / "empty.png").write_bytes(b"")
    policy = SecurityPolicy.from_args([data], [out])
    audit = AuditLog(tmp_path / "audit.jsonl")
    tools = MetrologyTools(policy, audit=audit)
    server = build_server(tools, audit=audit)
    return SimpleNamespace(policy=policy, audit=audit, tools=tools, server=server, data=data, out=out,
                           root=tmp_path, tmp_path=tmp_path)


def call(env, name: str, args: dict) -> dict:
    """Invoke a tool through the server (validation + audit) and return the structured payload."""
    return env.server.invoke_tool(name, args)["structuredContent"]


def call_response(env, name: str, args: dict) -> dict:
    return env.server.invoke_tool(name, args)


def rpc(env_or_server, method: str, params: dict | None = None, req_id=1) -> dict:
    srv = getattr(env_or_server, "server", env_or_server)
    return srv.handle({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
