"""Filesystem sandbox for image inputs and generated artifacts.

Every path that reaches the metrology engine passes through :class:`SecurityPolicy`:

* **Allowed roots** — inputs must live below one of ``allow_roots`` (the first
  root is also the base for relative paths).  ``..`` traversal, absolute paths
  outside the roots, sibling-prefix tricks (``/data2`` vs ``/data``) and Windows
  drive tricks are rejected with ``PATH_NOT_ALLOWED``.
* **Symlinks are refused** — no path component between the root and the file
  (nor the file itself) may be a symbolic link, even when it points inside the
  root (``SYMLINK_NOT_ALLOWED``).  The resolved path is re-checked against the
  root as defence in depth.
* **Output roots** — generated overlays / gauges / report JSON must be written
  below one of ``output_roots`` (default: the first allowed root); parent
  directories are created only inside that root.
* **Size / pixel / extension limits** — extension whitelist per artefact kind,
  max input bytes (80 MB default), empty-file rejection, and the image pixel
  budget is enforced by the caller with Pillow's header size.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp", ".tga")
CALIBRATION_EXTENSIONS = (".json",)
OVERLAY_EXTENSIONS = (".png", ".jpg", ".jpeg")
GAUGE_EXTENSIONS = (".svg",)
REPORT_EXTENSIONS = (".json",)

DEFAULT_MAX_INPUT_BYTES = 80 * 1024 * 1024
DEFAULT_MAX_IMAGE_PIXELS = 60_000_000


class SecurityError(Exception):
    """A path or size violated the sandbox policy; maps to a tool error ``{code, message}``."""

    def __init__(self, code: str, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict:
        d = {"code": self.code, "message": self.message}
        if self.details:
            d["details"] = self.details
        return d


def _norm_lexical(p: Path) -> Path:
    """Normalise ``..``/``.`` without resolving symlinks."""
    return Path(os.path.abspath(os.path.normpath(str(p))))


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


@dataclass
class SecurityPolicy:
    allow_roots: List[Path]
    output_roots: List[Path]
    max_input_bytes: int = DEFAULT_MAX_INPUT_BYTES
    max_image_pixels: int = DEFAULT_MAX_IMAGE_PIXELS
    allow_symlinks: bool = False

    # ------------------------------------------------------------------ constructors
    @classmethod
    def from_args(cls, allow_roots: Optional[Sequence[str | Path]] = None,
                  output_roots: Optional[Sequence[str | Path]] = None,
                  base_dir: Optional[str | Path] = None, **kwargs) -> "SecurityPolicy":
        base = Path(base_dir) if base_dir is not None else Path.cwd()
        raw_allow = list(allow_roots) if allow_roots else [base]
        allow: List[Path] = []
        for r in raw_allow:
            p = Path(r).expanduser()
            if not p.is_absolute():
                p = base / p
            if not p.exists():
                raise ValueError(f"allowed root does not exist: {p}")
            if not p.is_dir():
                raise ValueError(f"allowed root is not a directory: {p}")
            allow.append(p.resolve())
        raw_out = list(output_roots) if output_roots else [allow[0]]
        out: List[Path] = []
        for r in raw_out:
            p = Path(r).expanduser()
            if not p.is_absolute():
                p = base / p
            p = p.resolve()
            p.mkdir(parents=True, exist_ok=True)
            if not p.is_dir():
                raise ValueError(f"output root is not a directory: {p}")
            out.append(p)
        return cls(allow_roots=allow, output_roots=out, **kwargs)

    def describe(self) -> dict:
        return {
            "allow_roots": [str(p) for p in self.allow_roots],
            "output_roots": [str(p) for p in self.output_roots],
            "max_input_bytes": self.max_input_bytes,
            "max_image_pixels": self.max_image_pixels,
            "symlinks_allowed": self.allow_symlinks,
        }

    # ------------------------------------------------------------------ internals
    def _root_for(self, candidate: Path, roots: Sequence[Path]) -> Optional[Path]:
        for root in roots:
            if _is_under(candidate, root):
                return root
        return None

    def _check_symlinks(self, path: Path, root: Path) -> None:
        if self.allow_symlinks:
            return
        rel = path.relative_to(root)
        cur = root
        for part in rel.parts:
            cur = cur / part
            try:
                if cur.is_symlink():
                    raise SecurityError(
                        "SYMLINK_NOT_ALLOWED",
                        f"symlink rejected: {cur} (use the real file path inside the allowed root)",
                        {"path": str(cur), "root": str(root)})
            except OSError as exc:  # pragma: no cover - defensive
                raise SecurityError("PATH_NOT_ALLOWED", f"cannot inspect path {cur}: {exc}") from exc

    def _validate_raw(self, raw: object, label: str) -> str:
        if not isinstance(raw, str) or not raw.strip():
            raise SecurityError("INVALID_PATH", f"{label}: path must be a non-empty string")
        s = raw.strip()
        if "\x00" in s:
            raise SecurityError("INVALID_PATH", f"{label}: path contains a NUL byte")
        if len(s) > 4096:
            raise SecurityError("INVALID_PATH", f"{label}: path is too long ({len(s)} characters)")
        return s

    def _make_absolute(self, raw: str, base: Path) -> Path:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = base / p
        return _norm_lexical(p)

    # ------------------------------------------------------------------ inputs
    def resolve_input(self, raw: object, *, extensions: Optional[Iterable[str]] = None, label: str = "input",
                      must_exist: bool = True) -> Path:
        """Resolve and validate an input file path; returns the absolute path (no symlinks)."""
        s = self._validate_raw(raw, label)
        candidate = self._make_absolute(s, self.allow_roots[0])
        root = self._root_for(candidate, self.allow_roots)
        if root is None:
            raise SecurityError(
                "PATH_NOT_ALLOWED",
                f"{label}: {s!r} is outside the allowed roots ({', '.join(str(r) for r in self.allow_roots)})",
                {"path": s, "allow_roots": [str(r) for r in self.allow_roots]})
        if candidate == root:
            raise SecurityError("NOT_A_FILE", f"{label}: {candidate} is a directory, not a file")
        self._check_symlinks(candidate, root)
        # defence in depth: resolved location must still be inside the root
        resolved = candidate.resolve() if must_exist else Path(os.path.realpath(candidate))
        if not _is_under(resolved, root):
            raise SecurityError("PATH_NOT_ALLOWED", f"{label}: {s!r} escapes the allowed root after resolution")
        if must_exist:
            if not candidate.exists():
                raise SecurityError("FILE_NOT_FOUND", f"{label}: file not found: {candidate}", {"path": str(candidate)})
            if candidate.is_dir():
                raise SecurityError("NOT_A_FILE", f"{label}: {candidate} is a directory, not a file")
            if not candidate.is_file():
                raise SecurityError("NOT_A_FILE", f"{label}: {candidate} is not a regular file")
        if extensions is not None:
            exts = tuple(e.lower() if e.startswith(".") else "." + e.lower() for e in extensions)
            if candidate.suffix.lower() not in exts:
                raise SecurityError(
                    "UNSUPPORTED_EXTENSION",
                    f"{label}: extension {candidate.suffix or '(none)'} is not allowed here; allowed: {', '.join(exts)}",
                    {"path": str(candidate), "allowed": list(exts)})
        if must_exist:
            size = candidate.stat().st_size
            if size <= 0:
                raise SecurityError("EMPTY_FILE", f"{label}: file is empty (0 bytes): {candidate}")
            if size > self.max_input_bytes:
                raise SecurityError(
                    "FILE_TOO_LARGE",
                    f"{label}: file is {size / 1e6:.1f} MB, above the limit of {self.max_input_bytes / 1e6:.1f} MB",
                    {"size_bytes": size, "limit_bytes": self.max_input_bytes})
        return candidate

    # ------------------------------------------------------------------ outputs
    def resolve_output(self, raw: object, *, default_rel: str, extensions: Optional[Iterable[str]] = None,
                       label: str = "output") -> Path:
        """Resolve an output path inside one of the output roots and create its parent directories."""
        if raw is None:
            candidate = _norm_lexical(self.output_roots[0] / default_rel)
        else:
            s = self._validate_raw(raw, label)
            candidate = self._make_absolute(s, self.output_roots[0])
        root = self._root_for(candidate, self.output_roots)
        if root is None:
            raise SecurityError(
                "PATH_NOT_ALLOWED",
                f"{label}: {raw!r} is outside the output roots ({', '.join(str(r) for r in self.output_roots)})",
                {"path": str(raw), "output_roots": [str(r) for r in self.output_roots]})
        if candidate == root:
            raise SecurityError("NOT_A_FILE", f"{label}: {candidate} is a directory, not a file")
        # check existing components (up to the deepest existing ancestor) for symlinks / non-directories
        cur = root
        for part in candidate.relative_to(root).parts:
            cur = cur / part
            if cur.exists() or cur.is_symlink():
                if not self.allow_symlinks and cur.is_symlink():
                    raise SecurityError("SYMLINK_NOT_ALLOWED", f"{label}: symlink rejected: {cur}")
                if cur == candidate and cur.exists() and cur.is_dir():
                    raise SecurityError("NOT_A_FILE", f"{label}: {cur} is a directory, not a file")
                if cur != candidate and cur.exists() and not cur.is_dir():
                    raise SecurityError("NOT_A_DIRECTORY", f"{label}: a path component is a file, not a directory: {cur}")
        if extensions is not None:
            exts = tuple(e.lower() if e.startswith(".") else "." + e.lower() for e in extensions)
            if candidate.suffix.lower() not in exts:
                raise SecurityError(
                    "UNSUPPORTED_EXTENSION",
                    f"{label}: extension {candidate.suffix or '(none)'} is not allowed here; allowed: {', '.join(exts)}",
                    {"path": str(candidate), "allowed": list(exts)})
        parent = candidate.parent
        if not _is_under(_norm_lexical(parent), root):
            raise SecurityError("PATH_NOT_ALLOWED", f"{label}: parent directory escapes the output root")
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SecurityError("OUTPUT_ERROR", f"{label}: cannot create output directory {parent}: {exc}") from exc
        return candidate
