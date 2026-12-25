"""Filesystem sandbox: allowed roots, traversal, symlinks, extensions, size limits, outputs."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from metrology_mcp.security import (
    GAUGE_EXTENSIONS, IMAGE_EXTENSIONS, SecurityError, SecurityPolicy,
)


@pytest.fixture
def policy(tmp_path):
    data = tmp_path / "data"
    (data / "sub").mkdir(parents=True)
    (data / "img.png").write_bytes(b"PNGDATA")
    (data / "sub" / "deep.jpg").write_bytes(b"JPGDATA")
    (data / "empty.png").write_bytes(b"")
    (data / "notes.txt").write_text("text")
    (data / "a_dir.png").mkdir()
    out = tmp_path / "out"
    out.mkdir()
    return SecurityPolicy.from_args([data], [out]), data, out, tmp_path


def _err(fn, *a, **kw) -> SecurityError:
    with pytest.raises(SecurityError) as ei:
        fn(*a, **kw)
    return ei.value


def test_relative_and_absolute_input_paths(policy):
    pol, data, _out, _root = policy
    p1 = pol.resolve_input("img.png", extensions=IMAGE_EXTENSIONS)
    assert p1 == (data / "img.png").resolve()
    p2 = pol.resolve_input(str(data / "sub" / "deep.jpg"), extensions=IMAGE_EXTENSIONS)
    assert p2 == (data / "sub" / "deep.jpg").resolve()
    p3 = pol.resolve_input("sub/./deep.jpg", extensions=IMAGE_EXTENSIONS)
    assert p3 == (data / "sub" / "deep.jpg").resolve()


def test_paths_outside_the_root_are_rejected(policy):
    pol, data, out, root = policy
    outside = root / "secret.png"
    outside.write_bytes(b"x")
    e = _err(pol.resolve_input, str(outside))
    assert e.code == "PATH_NOT_ALLOWED"
    e2 = _err(pol.resolve_input, "../secret.png")
    assert e2.code == "PATH_NOT_ALLOWED"
    # sibling-prefix trick: <tmp>/data2 is NOT under <tmp>/data
    sib = root / "data2"
    sib.mkdir()
    (sib / "x.png").write_bytes(b"x")
    assert _err(pol.resolve_input, str(sib / "x.png")).code == "PATH_NOT_ALLOWED"
    assert _err(pol.resolve_input, str(root)).code == "PATH_NOT_ALLOWED"


def test_symlinks_are_rejected_even_inside_the_root(policy):
    pol, data, _out, root = policy
    target = data / "img.png"
    link = data / "link.png"
    link.symlink_to(target)
    e = _err(pol.resolve_input, str(link))
    assert e.code == "SYMLINK_NOT_ALLOWED"
    # symlinked directory component
    dlink = data / "dirlink"
    dlink.symlink_to(data / "sub")
    assert _err(pol.resolve_input, str(dlink / "deep.jpg")).code == "SYMLINK_NOT_ALLOWED"
    # symlink pointing outside the root
    outside = root / "outside.png"
    outside.write_bytes(b"x")
    escape = data / "escape.png"
    escape.symlink_to(outside)
    assert _err(pol.resolve_input, str(escape)).code == "SYMLINK_NOT_ALLOWED"


def test_missing_files_dirs_empty_and_bad_names(policy):
    pol, data, _out, _root = policy
    assert _err(pol.resolve_input, "missing.png").code == "FILE_NOT_FOUND"
    assert _err(pol.resolve_input, "a_dir.png").code == "NOT_A_FILE"
    assert _err(pol.resolve_input, "").code == "INVALID_PATH"
    assert _err(pol.resolve_input, "img.png\x00.png").code == "INVALID_PATH"
    assert _err(pol.resolve_input, "x" * 5000 + ".png").code == "INVALID_PATH"
    assert _err(pol.resolve_input, 123).code == "INVALID_PATH"
    assert _err(pol.resolve_input, "empty.png").code == "EMPTY_FILE"


def test_extension_whitelist(policy):
    pol, data, _out, _root = policy
    e = _err(pol.resolve_input, "notes.txt", extensions=IMAGE_EXTENSIONS)
    assert e.code == "UNSUPPORTED_EXTENSION" and ".png" in e.message
    (data / "ok.TIF").write_bytes(b"tif")
    assert pol.resolve_input("ok.TIF", extensions=IMAGE_EXTENSIONS).name == "ok.TIF"


def test_size_limit(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "big.png").write_bytes(b"x" * 2048)
    pol = SecurityPolicy.from_args([data], [data], max_input_bytes=1024)
    e = _err(pol.resolve_input, "big.png")
    assert e.code == "FILE_TOO_LARGE" and e.details["limit_bytes"] == 1024


def test_output_resolution_and_parent_creation(policy):
    pol, _data, out, root = policy
    p = pol.resolve_output(None, default_rel="metrology_out/x_overlay.png", extensions=IMAGE_EXTENSIONS)
    assert p == (out / "metrology_out" / "x_overlay.png") and p.parent.is_dir()
    p2 = pol.resolve_output(str(out / "custom" / "gauge.svg"), default_rel="unused.svg", extensions=GAUGE_EXTENSIONS)
    assert p2 == out / "custom" / "gauge.svg" and p2.parent.is_dir()
    rel = pol.resolve_output("rel/out.png", default_rel="unused.png", extensions=IMAGE_EXTENSIONS)
    assert rel == out / "rel" / "out.png"


def test_output_outside_root_symlink_and_extension_errors(policy):
    pol, data, out, root = policy
    outside = root / "elsewhere.png"
    assert _err(pol.resolve_output, str(outside), default_rel="x.png").code == "PATH_NOT_ALLOWED"
    assert _err(pol.resolve_output, "../elsewhere.png", default_rel="x.png").code == "PATH_NOT_ALLOWED"
    # symlink at target or parent is rejected
    target = out / "real.png"
    target.write_bytes(b"x")
    link = out / "link.png"
    link.symlink_to(target)
    assert _err(pol.resolve_output, str(link), default_rel="x.png").code == "SYMLINK_NOT_ALLOWED"
    dlink = out / "dirlink"
    dlink.symlink_to(out)
    assert _err(pol.resolve_output, str(dlink / "new.png"), default_rel="x.png", extensions=IMAGE_EXTENSIONS).code == "SYMLINK_NOT_ALLOWED"
    # extension
    e = _err(pol.resolve_output, str(out / "file.txt"), default_rel="x.svg", extensions=GAUGE_EXTENSIONS)
    assert e.code == "UNSUPPORTED_EXTENSION"
    # directory as target
    (out / "adir.svg").mkdir()
    assert _err(pol.resolve_output, str(out / "adir.svg"), default_rel="x.svg").code == "NOT_A_FILE"


def test_from_args_validates_roots(tmp_path):
    with pytest.raises(ValueError):
        SecurityPolicy.from_args([tmp_path / "does-not-exist"])
    f = tmp_path / "afile"
    f.write_text("x")
    with pytest.raises(ValueError):
        SecurityPolicy.from_args([f])
    pol = SecurityPolicy.from_args([tmp_path])  # default output root = first allow root
    assert pol.output_roots == [tmp_path.resolve()]
    pol2 = SecurityPolicy.from_args([tmp_path], [tmp_path / "new_out"])
    assert (tmp_path / "new_out").is_dir() and pol2.output_roots[0] == (tmp_path / "new_out").resolve()
    desc = pol.describe()
    assert desc["symlinks_allowed"] is False and str(tmp_path.resolve()) in desc["allow_roots"]


def test_output_path_with_a_file_as_parent_component(policy):
    pol, _data, out, _root = policy
    (out / "afile").write_text("x")
    e = _err(pol.resolve_output, str(out / "afile" / "child.png"), default_rel="x.png")
    assert e.code == "NOT_A_DIRECTORY"
