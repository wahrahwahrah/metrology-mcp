"""Implementations of the six MCP tools on top of ``ortho-crack-metrology``.

Every handler returns a :class:`ToolResult` with a JSON-able ``payload`` and an
``audit`` dict (inputs / sensor / summary / flags) that the server appends to
the hash-chained audit log.  Input problems become structured, non-fatal tool
errors ``{"ok": false, "error": {"code", "message", "hint"}}`` instead of
exceptions so the stdio server keeps running.
"""
from __future__ import annotations

import hashlib
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ortho_crack_metrology import __version__ as ORTHO_VERSION

from . import __version__ as MCP_VERSION
from .guardrail import (
    GRADE_ORDER, GUARDRAIL_POLICY, LIMITATIONS, NYQUIST_MIN_WIDTH_PX, assess_crack, build_reshoot_plan,
    explain_measurement_payload, shape_crack_payload,
)
from .jsonrpc import sanitize
from .security import (
    CALIBRATION_EXTENSIONS, GAUGE_EXTENSIONS, IMAGE_EXTENSIONS, OVERLAY_EXTENSIONS, REPORT_EXTENSIONS,
    SecurityError, SecurityPolicy,
)

DATA_AS_OF = "2026-12-25"
MAX_INLINE_SVG_BYTES = 64 * 1024
MATERIALS_CHOICES = ("concrete", "steel", "generic")
RESAMPLE_CHOICES = ("bilinear", "bicubic", "none", "nearest")


@dataclass
class ToolResult:
    payload: Dict[str, Any]
    is_error: bool = False
    error: Optional[Dict[str, Any]] = None
    audit: Dict[str, Any] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)


class ToolInputError(Exception):
    def __init__(self, code: str, message: str, hint: Optional[str] = None, details: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.details = details or {}


def _pkg() -> Dict[str, str]:
    return {"name": "ortho-crack-metrology", "version": ORTHO_VERSION, "mcp_server_version": MCP_VERSION}


def _round(obj: Any, nd: int = 4) -> Any:
    if isinstance(obj, bool) or obj is None:
        return obj
    if isinstance(obj, float):
        return None if not math.isfinite(obj) else round(obj, nd)
    if isinstance(obj, int):
        return obj
    if isinstance(obj, dict):
        return {k: _round(v, nd) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_round(v, nd) for v in obj]
    return sanitize(obj)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _error_result(exc: ToolInputError, *, audit: Optional[dict] = None) -> ToolResult:
    err: Dict[str, Any] = {"code": exc.code, "message": exc.message}
    if exc.hint:
        err["hint"] = exc.hint
    if exc.details:
        err["details"] = exc.details
    return ToolResult(payload={"ok": False, "error": err}, is_error=True, error=err, audit=audit or {})


# --------------------------------------------------------------------------- argument helpers
def _num_arg(args: Dict[str, Any], key: str, lo: float, hi: float, default: Optional[float] = None, *,
             exclusive_lo: bool = False, exclusive_hi: bool = False, required: bool = False) -> Optional[float]:
    if key not in args or args[key] is None:
        if required:
            raise ToolInputError("INPUT_REQUIRED", f"'{key}' is required", hint=f"pass a number {key}")
        return default
    v = args[key]
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
        raise ToolInputError("INPUT_TYPE", f"'{key}' must be a finite number (got {v!r})")
    f = float(v)
    too_low = f <= lo if exclusive_lo else f < lo
    too_high = f >= hi if exclusive_hi else f > hi
    if too_low or too_high:
        lo_txt = f"> {lo:g}" if exclusive_lo else f">= {lo:g}"
        hi_txt = f"< {hi:g}" if exclusive_hi else f"<= {hi:g}"
        raise ToolInputError("INPUT_OUT_OF_RANGE", f"'{key}' must be {lo_txt} and {hi_txt} (got {f:g})")
    return f


def _int_arg(args: Dict[str, Any], key: str, lo: int, hi: int, default: Optional[int] = None, *, required: bool = False) -> Optional[int]:
    if key not in args or args[key] is None:
        if required:
            raise ToolInputError("INPUT_REQUIRED", f"'{key}' is required")
        return default
    v = args[key]
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or float(v) != int(v):
        raise ToolInputError("INPUT_TYPE", f"'{key}' must be an integer (got {v!r})")
    iv = int(v)
    if iv < lo or iv > hi:
        raise ToolInputError("INPUT_OUT_OF_RANGE", f"'{key}' must be between {lo} and {hi} (got {iv})")
    return iv


def _resolve_camera(key: Any):
    from ortho_crack_metrology.sensors import get_camera

    if not isinstance(key, str) or not key.strip():
        raise ToolInputError("INPUT_TYPE", "'camera' must be a non-empty string")
    try:
        return get_camera(key)
    except KeyError as exc:
        raise ToolInputError("UNKNOWN_CAMERA", f"unknown camera {key!r}",
                             hint="call metrology_list_sensors; keys: dji_m4e_wide, dji_m4e_medium_tele, dji_m4e_tele, "
                                  "skydio_x10_wide, skydio_x10_narrow, skydio_x10_tele") from exc


# --------------------------------------------------------------------------- tools
class MetrologyTools:
    def __init__(self, policy: SecurityPolicy, audit: Any = None):
        self.policy = policy
        self.audit = audit  # AuditLog or None (the server appends records; explain looks run_ids up here)

    # ================================================================ 1. list_sensors
    def list_sensors(self, args: Dict[str, Any]) -> ToolResult:
        from ortho_crack_metrology.sensors import GRADE_MIN_PIXELS, list_cameras

        platform = args.get("platform")
        cams = list_cameras()
        if platform is not None:
            if not isinstance(platform, str) or not platform.strip():
                raise ToolInputError("INPUT_TYPE", "'platform' must be a non-empty string")
            pf = platform.strip().lower()
            cams = [c for c in cams if pf in c.platform.lower()]
            if not cams:
                raise ToolInputError("UNKNOWN_PLATFORM", f"no camera module matches platform {platform!r}",
                                     hint="omit platform or use 'DJI Matrice 4E' / 'Skydio X10'")
        include_notes = bool(args.get("include_notes", True))
        spec_fields = [
            "name", "platform", "role", "resolution_px", "sensor_width_mm", "sensor_height_mm", "focal_length_mm",
            "equivalent_focal_mm", "diagonal_fov_deg", "aperture_fstop", "aperture_range", "shutter_type",
            "min_focus_m", "min_shutter_s",
        ]
        sensors: List[Dict[str, Any]] = []
        for cam in cams:
            derived_names = set(cam.derived_fields)
            official: Dict[str, Any] = {}
            for f in spec_fields:
                if f in derived_names:
                    continue
                v = getattr(cam, f)
                if isinstance(v, tuple):
                    v = list(v)
                official[f] = v
            derived: Dict[str, Any] = {f: getattr(cam, f) for f in cam.derived_fields if hasattr(cam, f)}
            derived.update({
                "pixel_pitch_um": round(cam.pixel_pitch_um, 4),
                "crop_factor": round(cam.crop_factor, 3),
                "equivalent_focal_derived_mm": round(cam.equivalent_focal_derived_mm, 1),
                "n_pixels": cam.n_pixels,
                "fov_horizontal_deg": round(cam.fov_deg("horizontal"), 2),
                "fov_vertical_deg": round(cam.fov_deg("vertical"), 2),
                "default_exposure_s": cam.default_exposure_s,
            })
            sensor: Dict[str, Any] = {
                "key": cam.key,
                "official": _round(official),
                "derived": _round(derived),
                "derived_fields": list(cam.derived_fields),
                "official_fields": [f for f in spec_fields if f not in derived_names],
                "provenance": cam.source,
                "min_shutter_text": f"1/{int(round(1 / cam.min_shutter_s))} s",
                "default_exposure_text": f"1/{int(round(1 / cam.default_exposure_s))} s",
                "aperture_range_text": f"f/{cam.aperture_range[0]:g} - f/{cam.aperture_range[1]:g}",
            }
            if include_notes:
                sensor["notes"] = cam.notes
            sensors.append(sensor)
        payload = {
            "ok": True, "tool": "metrology_list_sensors", "package": _pkg(),
            "data_as_of": DATA_AS_OF,
            "count": len(sensors),
            "sensors": sensors,
            "field_legend": {
                "official": "printed in the manufacturer specification (per-sensor 'provenance' holds the source URL, checked " + DATA_AS_OF + ")",
                "derived": "computed from official numbers (FOV, pixel count) — NOT manufacturer-published. DJI does not publish sensor mm / focal mm / pixel pitch for the M4E modules; they are solved from the diagonal FOV and flagged here. Derived pixel pitch uncertainty is about +/-5 %.",
            },
            "grade_thresholds_px": dict(GRADE_MIN_PIXELS),
            "notes": [
                "Report 'official' numbers as manufacturer specs and label anything from 'derived' as derived.",
                "Skydio X10 intrinsics (sensor size, focal length, pixel size) come from Skydio's published camera metadata table.",
            ],
        }
        audit = {"inputs": [], "sensor": {}, "summary": {"cameras": [s["key"] for s in sensors]}, "flags": []}
        return ToolResult(payload=payload, audit=audit)

    # ================================================================ 2. compute_gsd
    def compute_gsd(self, args: Dict[str, Any]) -> ToolResult:
        from ortho_crack_metrology.sensors import grade_summary

        cam = _resolve_camera(args.get("camera"))
        distance_m = _num_arg(args, "distance_m", 0, 2000, exclusive_lo=True, required=True)
        incidence = _num_arg(args, "incidence_deg", 0, 88, 0.0, exclusive_hi=True)
        speed = _num_arg(args, "speed_mps", 0, 30, 0.0)
        exposure = _num_arg(args, "exposure_s", 0, 2.0, exclusive_lo=True)
        aperture = _num_arg(args, "aperture", 0.5, 32, None)
        resample = str(args.get("resample") or "bilinear").lower()
        if resample not in RESAMPLE_CHOICES:
            raise ToolInputError("INPUT_OUT_OF_RANGE", f"'resample' must be one of {list(RESAMPLE_CHOICES)} (got {resample!r})")
        ortho_scale = _num_arg(args, "ortho_scale", 1.0, 8.0, 1.0)
        target = _num_arg(args, "target_width_mm", 0, 100, exclusive_lo=True)
        if exposure is not None and exposure < cam.min_shutter_s * (1 - 1e-9):
            raise ToolInputError(
                "INPUT_OUT_OF_RANGE",
                f"exposure_s={exposure:g} s is shorter than {cam.key}'s minimum shutter time 1/{int(round(1 / cam.min_shutter_s))} s",
                hint=f"use exposure_s >= {cam.min_shutter_s:.6f}")
        if aperture is not None and not (cam.aperture_range[0] - 1e-9 <= aperture <= cam.aperture_range[1] + 1e-9):
            raise ToolInputError(
                "INPUT_OUT_OF_RANGE",
                f"aperture f/{aperture:g} is outside {cam.key}'s aperture range f/{cam.aperture_range[0]:g}-f/{cam.aperture_range[1]:g}",
                hint=f"choose an f-number within f/{cam.aperture_range[0]:g}-f/{cam.aperture_range[1]:g}")
        try:
            stack = cam.optical_stack(float(distance_m), incidence_deg=float(incidence), aperture=aperture,
                                      speed_mps=float(speed), exposure_s=exposure, resample=resample, ortho_scale=float(ortho_scale))
        except ValueError as exc:
            raise ToolInputError("INPUT_OUT_OF_RANGE", str(exc)) from exc
        gsd = stack.gsd_nadir_mm
        nyquist = {
            "two_pixel_period_mm": round(2.0 * gsd, 4),
            "width_thresholds_mm": {"A": round(3.0 * gsd, 4), "B": round(1.0 * gsd, 4), "C": round(0.5 * gsd, 4)},
            "note": ("Nyquist: a feature needs >= 2 samples (2 px) to be reconstructed; the guardrail withholds widths below "
                     f"{NYQUIST_MIN_WIDTH_PX:g} px (grade-B floor) as sub-Nyquist."),
        }
        grade_block = None
        flags: List[str] = []
        if target is not None:
            g = grade_summary(stack, float(target))
            w_px = g["width_px"]
            grade_block = {
                "target_width_mm": float(target),
                "width_px": round(w_px, 3),
                "grade": g["grade"],
                "nominal_snr": round(g["nominal_snr"], 2),
                "resolved": bool(g["resolved"]),
                "psf_fwhm_px": round(g["psf_fwhm_px"], 3),
                "grade_rule": "A: w>=3px & FWHM<=0.9w & SNR>=5; B: w>=1px & SNR>=3.5; C: w>=0.5px; else UNRESOLVABLE",
                "reportable_by_guardrail": bool(g["grade"] in ("A", "B") and w_px >= NYQUIST_MIN_WIDTH_PX),
                "sub_nyquist": bool(w_px < 2.0),
                "below_measurement_floor": bool(w_px < NYQUIST_MIN_WIDTH_PX),
            }
            if not grade_block["reportable_by_guardrail"]:
                flags.append("GUARDRAIL_WOULD_BLOCK")
        payload = {
            "ok": True, "tool": "metrology_compute_gsd", "package": _pkg(),
            "camera": {"key": cam.key, "name": cam.name, "platform": cam.platform, "role": cam.role},
            "inputs": {
                "distance_m": float(distance_m), "incidence_deg": float(incidence), "speed_mps": float(speed),
                "exposure_s": round(stack.exposure_s, 6), "exposure_text": f"1/{int(round(1 / stack.exposure_s))} s",
                "exposure_defaulted": "exposure_s" not in args or args.get("exposure_s") is None,
                "aperture": round(stack.aperture, 2), "resample": stack.resample, "ortho_scale": float(ortho_scale),
                "target_width_mm": None if target is None else float(target),
            },
            "gsd": {
                "nadir_mm_per_px": round(stack.gsd_nadir_mm, 5),
                "across_tilt_mm_per_px": round(stack.gsd_across_mm, 5),
                "along_tilt_mm_per_px": round(stack.gsd_along_mm, 5),
            },
            "psf": {
                "sigma_total_px": round(stack.sigma_total_px, 4),
                "sigma_components_px": {
                    "diffraction": round(stack.sigma_diffraction_px, 4),
                    "lens": round(stack.sigma_lens_px, 4),
                    "pixel": round(stack.sigma_pixel_px, 4),
                    "motion": round(stack.sigma_motion_px, 4),
                    "resample": round(stack.sigma_resample_px, 4),
                    "pre_sample": round(stack.sigma_presample_px, 4),
                },
                "fwhm_px": round(stack.psf_fwhm_px, 4),
                "fwhm_mm": round(stack.psf_fwhm_mm, 4),
                "effective_gsd_mm": round(stack.effective_gsd_mm, 4),
            },
            "nyquist": nyquist,
            "grade": grade_block,
            "formulas": {
                "gsd_mm": "pixel_pitch_um * 1e-3 * (distance_m * 1000) / focal_length_mm",
                "sigma_motion_px": "speed_mps * exposure_s * 1000 / gsd_mm / sqrt(12)",
                "psf_fwhm_px": "2.35482 * sqrt(diffraction^2 + lens^2 + pixel^2 + motion^2 + resample^2)",
                "effective_gsd_mm": "max(gsd_mm, psf_fwhm_mm)",
            },
            "assumptions": [
                "PSF terms are Gaussian-equivalent sigmas combined in quadrature (Airy disk -> sigma = 0.436*lambda*N/pitch).",
                "sigma_lens = 0.45 px default residual blur; calibrate the PSF with a known-width gauge for a real site.",
                "Metashape orthomosaics are resampled bilinearly (sigma = sqrt(1/6) px per axis).",
            ],
            "warnings": [],
        }
        audit = {
            "inputs": [],
            "sensor": {"camera": cam.key, "distance_m": float(distance_m), "incidence_deg": float(incidence),
                       "speed_mps": float(speed), "exposure_s": round(stack.exposure_s, 6), "aperture": round(stack.aperture, 2),
                       "resample": stack.resample},
            "summary": {"gsd_mm": round(stack.gsd_nadir_mm, 5), "psf_fwhm_px": round(stack.psf_fwhm_px, 4),
                        "sigma_total_px": round(stack.sigma_total_px, 4),
                        "grade": grade_block["grade"] if grade_block else None,
                        "target_width_mm": None if target is None else float(target)},
            "flags": flags,
        }
        return ToolResult(payload=payload, audit=audit)

    # ================================================================ 3. plan_flight
    def plan_flight(self, args: Dict[str, Any]) -> ToolResult:
        from ortho_crack_metrology.orthomosaic_error import MATERIALS
        from ortho_crack_metrology.planner import plan_camera
        from ortho_crack_metrology.sensors import GRADE_MIN_PIXELS, list_cameras

        width = _num_arg(args, "width_mm", 0, 50, exclusive_lo=True, required=True)
        grade = str(args.get("grade") or "B").strip().upper()
        if grade not in GRADE_MIN_PIXELS:
            raise ToolInputError("INPUT_OUT_OF_RANGE", f"'grade' must be one of A, B, C (got {args.get('grade')!r})",
                                 hint="grade A = contrast-independent (>= 3 px), grade B = minimum reportable (>= 1 px), grade C = detection only")
        camera_key = args.get("camera")
        cams = [_resolve_camera(camera_key)] if camera_key is not None else list_cameras()
        speed = _num_arg(args, "speed_mps", 0, 20, 1.0)
        exposure = _num_arg(args, "exposure_s", 0, 2.0, exclusive_lo=True)
        aperture = _num_arg(args, "aperture", 0.5, 32, None)
        material = str(args.get("material") or "concrete").lower()
        if material not in MATERIALS:
            raise ToolInputError("INPUT_OUT_OF_RANGE", f"'material' must be one of {sorted(MATERIALS)} (got {material!r})")
        safety = _num_arg(args, "safety_factor", 0.5, 0.95, 0.85)
        if camera_key is not None and len(cams) == 1:
            cam0 = cams[0]
            if aperture is not None and not (cam0.aperture_range[0] - 1e-9 <= aperture <= cam0.aperture_range[1] + 1e-9):
                raise ToolInputError("INPUT_OUT_OF_RANGE",
                                     f"aperture f/{aperture:g} is outside {cam0.key}'s aperture range f/{cam0.aperture_range[0]:g}-f/{cam0.aperture_range[1]:g}")
            if exposure is not None and exposure < cam0.min_shutter_s * (1 - 1e-9):
                raise ToolInputError("INPUT_OUT_OF_RANGE",
                                     f"exposure_s={exposure:g} s is shorter than {cam0.key}'s minimum shutter 1/{int(round(1 / cam0.min_shutter_s))} s")

        rows: List[Dict[str, Any]] = []
        for cam in cams:
            if aperture is not None and not (cam.aperture_range[0] - 1e-9 <= aperture <= cam.aperture_range[1] + 1e-9):
                rows.append({"camera": cam.key, "camera_name": cam.name, "grade": grade, "feasible": False,
                             "error": f"aperture f/{aperture:g} is outside {cam.key}'s range f/{cam.aperture_range[0]:g}-f/{cam.aperture_range[1]:g}"})
                continue
            if exposure is not None and exposure < cam.min_shutter_s * (1 - 1e-9):
                rows.append({"camera": cam.key, "camera_name": cam.name, "grade": grade, "feasible": False,
                             "error": f"exposure_s={exposure:g} s is shorter than {cam.key}'s minimum shutter 1/{int(round(1 / cam.min_shutter_s))} s"})
                continue
            try:
                p = plan_camera(cam, float(width), grade, material=material, speed_mps=float(speed),
                                exposure_s=exposure, aperture=aperture, safety_factor=float(safety))
            except ValueError as exc:
                rows.append({"camera": cam.key, "camera_name": cam.name, "grade": grade, "feasible": False, "error": str(exc)})
                continue
            rec_d = p.get("recommended_distance_m")
            rec_d_ok = isinstance(rec_d, (int, float)) and math.isfinite(float(rec_d)) and 0 < float(rec_d) < 1e9
            grade_at = str(p.get("grade_at_recommended") or "UNRESOLVABLE")
            flags = list(p.get("flags") or [])
            feasible = bool(rec_d_ok and GRADE_ORDER.get(grade_at, 0) >= GRADE_ORDER.get(grade, 0)
                            and not ({"not_achievable_optics", "min_focus"} & set(flags)))
            def _rf(v: Optional[float], nd: int = 3) -> Optional[float]:
                return round(float(v), nd) if isinstance(v, (int, float)) and math.isfinite(float(v)) else None

            row: Dict[str, Any] = {
                "camera": cam.key,
                "camera_name": cam.name,
                "grade": grade,
                "feasible": feasible,
                "target_width_mm": float(width),
                "speed_mps": float(speed),
                "exposure_s": _rf(p.get("exposure_s"), 6),
                "default_shutter_text": p.get("default_shutter_text"),
                "required_shutter_text": p.get("required_shutter_text"),
                "required_exposure_s": _rf(p.get("required_exposure_s"), 6),
                "recommended_distance_m": _rf(rec_d),
                "recommended_gsd_mm": _rf(p.get("recommended_gsd_mm"), 5),
                "recommended_width_px": _rf(p.get("recommended_width_px"), 2),
                "recommended_psf_fwhm_px": _rf(p.get("recommended_psf_fwhm_px"), 3),
                "max_distance_geometry_m": _rf(p.get("max_distance_geometry_m")),
                "max_distance_optics_m": _rf(p.get("max_distance_optics_m")),
                "max_distance_model_m": _rf(p.get("max_distance_model_m")),
                "max_distance_at_speed_m": _rf(p.get("max_distance_model_m")),
                "max_distance_m": _rf(p.get("max_distance_m")),
                "max_speed_default_exposure_mps": _rf(p.get("max_speed_default_exposure_mps")),
                "max_speed_min_shutter_mps": _rf(p.get("max_speed_min_shutter_mps")),
                "min_focus_m": p.get("min_focus_m"),
                "aperture": p.get("aperture"),
                "grade_at_recommended": grade_at,
                "grade_hover_at_recommended": p.get("grade_hover_at_recommended"),
                "flags": flags,
            }
            rows.append(row)
        rows.sort(key=lambda r: (0 if r.get("feasible") else 1, -(r.get("recommended_distance_m") or -1.0), r.get("camera", "")))
        feasible_rows = [r for r in rows if r.get("feasible")]
        recommendation = None
        if feasible_rows:
            best = feasible_rows[0]
            recommendation = {
                "camera": best["camera"], "camera_name": best["camera_name"], "grade": grade,
                "recommended_distance_m": best["recommended_distance_m"], "recommended_gsd_mm": best["recommended_gsd_mm"],
                "recommended_width_px": best["recommended_width_px"], "required_shutter_text": best["required_shutter_text"],
                "max_speed_default_exposure_mps": best["max_speed_default_exposure_mps"],
                "why": "largest recommended standoff among the feasible modules",
                "summary": (f"Fly {best['camera']} at <= {best['recommended_distance_m']} m ({best['recommended_gsd_mm']} mm/px, "
                            f"{best['recommended_width_px']} px crack, shutter {best['required_shutter_text']}) for grade {grade} at {width:g} mm."),
            }
        payload: Dict[str, Any] = {
            "ok": True, "tool": "metrology_plan_flight", "package": _pkg(),
            "target": {"width_mm": float(width), "grade": grade, "material": material, "speed_mps": float(speed),
                       "exposure_s": exposure, "aperture": aperture, "safety_factor": float(safety),
                       "exposure_note": "per-camera default hover exposure when exposure_s is null (1/500 mech, 1/1000 electronic)"},
            "recommendation": recommendation,
            "plans": rows,
            "definitions": {
                "max_distance_geometry_m": "width / grade_min_px * GSD (pixel count only)",
                "max_distance_optics_m": "full PSF budget in hover (speed 0)",
                "max_distance_model_m": "full PSF budget at the assumed speed and shutter",
                "recommended_distance_m": "safety_factor x min(geometry, hover optics), floored at the camera's closest focus",
                "required_shutter_text": "longest shutter that keeps the grade at the recommended distance and assumed speed",
                "max_speed_default_exposure_mps": "fastest safe speed at the default shutter",
            },
            "flags_legend": {
                "not_achievable_optics": "the target width/grade cannot be reached by this module even in hover",
                "min_focus": "the geometry allows a closer distance than the lens can focus",
                "needs_fast_shutter": "grade is reached only with a shorter shutter than the default",
                "slow_down": "even the shortest shutter is not enough at this speed — slow down",
                "motion_blur_limited": "the speed limit reduces the distance by more than 10 % vs hover",
                "diffraction_notable": "diffraction is > 35 % of the PSF variance (stopped-down aperture)",
            },
            "warnings": [],
            "notes": [
                "Grade C is detection only: the measurement guardrail withholds a width for grade C cracks — plan grade B (>= 1 px) or A (>= 3 px) when a reportable width is needed.",
                "Recommended distances are model predictions; keep the legal minimum altitude and local rules.",
            ],
        }
        flags_out: List[str] = []
        if grade == "C":
            flags_out.append("GRADE_C_DETECTION_ONLY")
        if not feasible_rows:
            flags_out.append("NO_FEASIBLE_CAMERA")
            # suggest the next lower grade that is achievable, computed on demand
            order = ["A", "B", "C"]
            lower = [g for g in order[order.index(grade) + 1:]] if grade in order else []
            fallback: List[Dict[str, Any]] = []
            for g in lower:
                for cam in cams:
                    try:
                        p = plan_camera(cam, float(width), g, material=material, speed_mps=float(speed),
                                        exposure_s=exposure, aperture=aperture, safety_factor=float(safety))
                    except ValueError:
                        continue
                    rd = p.get("recommended_distance_m")
                    if not (isinstance(rd, (int, float)) and math.isfinite(float(rd)) and 0 < rd < 1e9):
                        continue
                    if {"not_achievable_optics", "min_focus"} & set(p.get("flags") or []):
                        continue
                    g_at = str(p.get("grade_at_recommended") or "UNRESOLVABLE")
                    if GRADE_ORDER.get(g_at, 0) < GRADE_ORDER.get(g, 0):
                        continue
                    fallback.append({"grade": g, "camera": cam.key, "recommended_distance_m": round(float(rd), 3),
                                     "recommended_width_px": round(float(p["recommended_width_px"]), 2),
                                     "required_shutter_text": p.get("required_shutter_text"),
                                     "grade_at_recommended": p.get("grade_at_recommended")})
            fallback.sort(key=lambda r: (-(r["recommended_distance_m"] or 0), r["camera"]))
            payload["fallback_for_lower_grades"] = fallback[:6]
            payload["recommendation_hint"] = ("No module reaches the requested grade for this width at this speed — consider a lower grade "
                                              "(fallback_for_lower_grades, note grade C is detection only), a slower speed or a shorter shutter.")
        audit = {
            "inputs": [],
            "sensor": {"camera": camera_key, "width_mm": float(width), "grade": grade, "speed_mps": float(speed),
                       "exposure_s": exposure, "aperture": aperture, "material": material, "safety_factor": float(safety)},
            "summary": {"n_plans": len(rows), "n_feasible": len(feasible_rows),
                        "recommended_camera": recommendation["camera"] if recommendation else None,
                        "recommended_distance_m": recommendation["recommended_distance_m"] if recommendation else None},
            "flags": flags_out,
        }
        return ToolResult(payload=payload, audit=audit)

    # ================================================================ 4. measure_crack
    def measure_crack(self, args: Dict[str, Any]) -> ToolResult:
        from ortho_crack_metrology.calibration import CalibrationStore
        from ortho_crack_metrology.crack_measure import MeasurementConfig, draw_overlay, measure_image
        from ortho_crack_metrology.metashape_io import read_geotiff_info

        t0 = time.perf_counter()
        warnings: List[str] = []
        img_path = self.policy.resolve_input(args.get("image_path"), extensions=IMAGE_EXTENSIONS, label="image_path")
        size_bytes = img_path.stat().st_size
        img_sha = _sha256_file(img_path)
        try:
            from PIL import Image

            with Image.open(img_path) as im:
                dims = im.size
        except Exception as exc:
            raise ToolInputError("IMAGE_DECODE_FAILED", f"cannot decode image {img_path.name}: {exc}") from exc
        if dims[0] * dims[1] > self.policy.max_image_pixels:
            raise ToolInputError("IMAGE_TOO_LARGE",
                                 f"image is {dims[0]}x{dims[1]} = {dims[0] * dims[1] / 1e6:.1f} MP, above the {self.policy.max_image_pixels / 1e6:.0f} MP limit",
                                 hint="crop a patch around the crack and measure that")

        gsd_mm = _num_arg(args, "gsd_mm", 1e-4, 1000.0, None, exclusive_lo=True)
        distance_m = _num_arg(args, "distance_m", 0, 2000.0, None, exclusive_lo=True)
        speed = _num_arg(args, "speed_mps", 0, 30.0, 0.0)
        exposure = _num_arg(args, "exposure_s", 0, 2.0, None, exclusive_lo=True)
        aperture = _num_arg(args, "aperture", 0.5, 32.0, None)
        sigma_arg = _num_arg(args, "sigma_px", 0.05, 50.0, None, exclusive_lo=True)
        incidence = _num_arg(args, "incidence_deg", 0, 88.0, 0.0, exclusive_hi=True)
        tilt_axis = _num_arg(args, "tilt_axis_deg", -360.0, 360.0, 0.0)
        contrast_fixed = _num_arg(args, "contrast_fixed", 0.05, 1.5, None, exclusive_lo=True)
        max_cracks = _int_arg(args, "max_cracks", 1, 10, 3)
        min_length = _num_arg(args, "min_length_px", 5.0, 5000.0, 24.0)
        ortho_rectified = bool(args.get("ortho_rectified", True))
        include_points = bool(args.get("include_points", False))
        save_overlay = bool(args.get("save_overlay", True))
        material = str(args.get("material") or "concrete").lower()
        if material not in MATERIALS_CHOICES:
            raise ToolInputError("INPUT_OUT_OF_RANGE", f"'material' must be one of {list(MATERIALS_CHOICES)} (got {material!r})")
        resample_given = args.get("resample_kernel") is not None
        resample = str(args.get("resample_kernel") or "bilinear").lower()
        if resample not in ("bilinear", "bicubic", "none"):
            raise ToolInputError("INPUT_OUT_OF_RANGE", "'resample_kernel' must be bilinear, bicubic or none")

        cam = None
        cam_key: Optional[str] = None
        if args.get("camera") is not None:
            cam = _resolve_camera(args.get("camera"))
            cam_key = cam.key

        # calibration store
        rec = None
        cal_path: Optional[Path] = None
        if args.get("calibration_path") is not None:
            cal_path = self.policy.resolve_input(args.get("calibration_path"), extensions=CALIBRATION_EXTENSIONS, label="calibration_path")
            try:
                store = CalibrationStore(cal_path)
                rec = store.lookup(cam_key, material)
            except Exception as exc:
                raise ToolInputError("CALIBRATION_INVALID", f"cannot read calibration store {cal_path.name}: {exc}") from exc
            if rec is None:
                warnings.append(f"calibration file has no record for camera={cam_key!r} material={material!r}; continuing without it")
            elif not resample_given and getattr(rec, "resample", None):
                resample = rec.resample

        # sigma / GSD resolution
        sigma_px = sigma_arg
        sigma_source = "explicit sigma_px" if sigma_arg is not None else None
        gsd_source = "explicit gsd_mm" if gsd_mm is not None else None
        stack = None
        if cam is not None and distance_m is not None:
            try:
                stack = cam.optical_stack(float(distance_m), incidence_deg=float(incidence), aperture=aperture,
                                          speed_mps=float(speed), exposure_s=exposure, resample=resample)
            except ValueError as exc:
                raise ToolInputError("INPUT_OUT_OF_RANGE", str(exc)) from exc
            if sigma_px is None:
                sigma_px = float(stack.sigma_total_px)
                sigma_source = f"camera model ({cam.key} @ {distance_m:g} m)"
            if gsd_mm is None:
                gsd_mm = float(stack.gsd_nadir_mm)
                gsd_source = f"camera model ({cam.key} @ {distance_m:g} m)"
        elif cam is not None and gsd_mm is not None and sigma_px is None:
            d_implied = float(cam.distance_for_gsd_m(float(gsd_mm)))
            try:
                stack = cam.optical_stack(d_implied, incidence_deg=float(incidence), aperture=aperture,
                                          speed_mps=float(speed), exposure_s=exposure, resample=resample)
            except ValueError as exc:
                raise ToolInputError("INPUT_OUT_OF_RANGE", str(exc)) from exc
            sigma_px = float(stack.sigma_total_px)
            sigma_source = f"camera model ({cam.key} @ implied {d_implied:.2f} m from gsd_mm)"
            warnings.append(f"distance_m not given: PSF sigma derived from camera {cam.key} at the implied distance {d_implied:.2f} m for GSD {gsd_mm:g} mm/px")
        if gsd_mm is None and img_path.suffix.lower() in (".tif", ".tiff"):
            try:
                oinfo = read_geotiff_info(img_path)
                if oinfo.gsd_mm:
                    gsd_mm = float(oinfo.gsd_mm)
                    gsd_source = "GeoTIFF / world file"
            except Exception:
                pass
        if sigma_px is None and rec is not None:
            sigma_px = float(rec.sigma_total_px)
            sigma_source = "calibration store"
        if gsd_mm is None:
            raise ToolInputError("INPUT_REQUIRED", "GSD unknown",
                                 hint="pass gsd_mm (mm/px), or camera + distance_m (derived from the sensor model), or a GeoTIFF with a world file")
        if sigma_px is None:
            raise ToolInputError("INPUT_REQUIRED", "PSF sigma unknown",
                                 hint="pass sigma_px, or camera + distance_m (camera PSF model), or calibration_path (calibrated sigma)")
        if not (1e-4 < gsd_mm <= 1000):
            raise ToolInputError("INPUT_OUT_OF_RANGE", f"gsd_mm={gsd_mm:g} is implausible (expected 0.0001..1000 mm/px)")
        if not (0.05 <= sigma_px <= 50):
            raise ToolInputError("INPUT_OUT_OF_RANGE", f"sigma_px={sigma_px:g} is implausible (expected 0.05..50 px)")

        contrast_mean = contrast_sd = None
        contrast_source = "explicit contrast_fixed" if contrast_fixed is not None else "material prior"
        if contrast_fixed is None and rec is not None and getattr(rec, "contrast", None) is not None:
            contrast_mean = float(rec.contrast)
            contrast_sd = float(rec.contrast_sd)
            contrast_source = "calibration store"

        cfg = MeasurementConfig(
            gsd_mm=float(gsd_mm), sigma_px=float(sigma_px), material=material, ortho_rectified=ortho_rectified,
            incidence_deg=float(incidence), tilt_axis_deg=float(tilt_axis), contrast_mean=contrast_mean,
            contrast_sd=contrast_sd, contrast_fixed=contrast_fixed, resample_kernel=resample,
            max_cracks=int(max_cracks), min_length_px=float(min_length),
        )
        t_meas = time.perf_counter()
        try:
            rep = measure_image(str(img_path), cfg)
        except Exception as exc:
            raise ToolInputError("MEASUREMENT_FAILED", f"measurement failed on {img_path.name}: {exc}") from exc
        meas_ms = int(round((time.perf_counter() - t_meas) * 1000))
        crack_objs = list(rep.get("cracks") or [])

        # ---- guardrail + shaping
        cracks_out: List[Dict[str, Any]] = []
        all_flags: List[str] = []
        n_blocked = 0
        for idx, c in enumerate(crack_objs):
            d = c.to_dict(include_points=False)
            d.pop("polyline_px", None)
            g = assess_crack(d)
            shaped = shape_crack_payload(d, g)
            shaped["index"] = idx
            shaped["contrast_source"] = contrast_source
            if include_points and getattr(c, "points", None):
                shaped["points"] = c.points
            cracks_out.append(shaped)
            n_blocked += 0 if g["reportable"] else 1
            for f in g["flags"]:
                if f not in all_flags:
                    all_flags.append(f)
        n_reportable = len(cracks_out) - n_blocked

        # ---- overlay
        overlay_path: Optional[str] = None
        want_overlay = save_overlay and (crack_objs or args.get("overlay_path") is not None)
        if want_overlay:
            overlay_out = self.policy.resolve_output(
                args.get("overlay_path") or None,
                default_rel=f"metrology_out/{img_path.stem}_overlay.png",
                extensions=OVERLAY_EXTENSIONS, label="overlay_path")
            try:
                im = draw_overlay(str(img_path), crack_objs, scale=2)
                if overlay_out.suffix.lower() in (".jpg", ".jpeg"):
                    im.convert("RGB").save(overlay_out, "JPEG", quality=92)
                else:
                    im.save(overlay_out, "PNG")
                overlay_path = str(overlay_out)
            except Exception as exc:
                warnings.append(f"overlay rendering failed: {exc}")

        # ---- re-shoot plan for blocked cracks
        reshoot = None
        if n_blocked > 0:
            first_blocked = next(c for c in cracks_out if not c.get("reportable"))
            obs_px = first_blocked.get("observed_width_px") or 0.0
            if obs_px > 0:
                try:
                    reshoot = build_reshoot_plan(obs_px, float(gsd_mm), camera=cam_key, distance_m=distance_m,
                                                 speed_mps=float(speed), exposure_s=exposure, material=material)
                except Exception as exc:  # pragma: no cover - defensive
                    warnings.append(f"re-shoot plan failed: {exc}")

        # ---- payload
        if not cracks_out:
            message = "No crack candidate passed the detection pipeline (line filter, skeleton, elongation/length, profile fit)."
            recommendations = [
                "Check that the crop contains the crack and that it is in focus at the reported GSD.",
                "Verify gsd_mm / sigma_px (or camera + distance_m) — a mismatched PSF widens the search window or lowers SNR.",
                "Tighten the crop around the crack, or lower min_length_px for short cracks; try material='generic' if the surface is neither concrete nor steel.",
                "Do not report any crack width: no measurement exists for this image.",
            ]
        else:
            message = None
            recommendations = None
        payload: Dict[str, Any] = {
            "ok": True, "tool": "metrology_measure_crack", "package": _pkg(),
            "image": {"path": str(img_path), "file_sha256": img_sha, "size_bytes": size_bytes, "width": dims[0], "height": dims[1]},
            "inputs": {
                "gsd_mm": round(float(gsd_mm), 5), "gsd_source": gsd_source,
                "sigma_px": round(float(sigma_px), 4), "sigma_source": sigma_source,
                "material": material, "ortho_rectified": ortho_rectified, "incidence_deg": float(incidence),
                "tilt_axis_deg": float(tilt_axis), "camera": cam_key, "distance_m": distance_m,
                "speed_mps": float(speed), "exposure_s": exposure, "resample_kernel": resample,
                "max_cracks": int(max_cracks), "min_length_px": float(min_length),
                "contrast_fixed": contrast_fixed, "contrast_source": contrast_source,
                "calibration_record": None if rec is None else {
                    "camera": rec.camera, "material": rec.material, "contrast": round(float(rec.contrast), 4),
                    "contrast_sd": round(float(rec.contrast_sd), 4), "sigma_total_px": round(float(rec.sigma_total_px), 4),
                    "target_width_mm": rec.target_width_mm, "method": rec.method, "created_utc": rec.created_utc},
            },
            "guardrail": {
                "policy": GUARDRAIL_POLICY,
                "any_blocked": n_blocked > 0, "n_cracks": len(cracks_out), "n_reportable": n_reportable,
                "n_blocked": n_blocked, "flags": sorted(all_flags),
            },
            "n_cracks_found": len(cracks_out),
            "n_candidates": rep.get("n_candidates"),
            "cracks": cracks_out,
            "reshoot_plan": reshoot,
            "overlay_png": overlay_path,
            "config": {"psf_fwhm_px": round(float(cfg.psf_fwhm_resolved_px), 4), "measurement_ms": meas_ms},
            "detection": _round(rep.get("detection") or {}, 4),
            "message": message,
            "recommendations": recommendations,
            "warnings": warnings,
            "limits": LIMITATIONS[:3],
            "next_step": ("Call metrology_explain_uncertainty with audit.run_id (or measurement=<this payload>) for a report-ready explanation. "
                          "Never quote a blocked crack's pixel width as a mm value."),
        }
        if args.get("report_json_path") is not None:
            rp = self.policy.resolve_output(args.get("report_json_path"), default_rel=f"metrology_out/{img_path.stem}_report.json",
                                            extensions=REPORT_EXTENSIONS, label="report_json_path")
            import json as _json

            rp.write_text(_json.dumps(sanitize(payload), ensure_ascii=False, indent=1, allow_nan=False) + "\n", encoding="utf-8")
            payload["report_json"] = str(rp)

        inputs_audit = [{"role": "image", "path": str(img_path), "sha256": img_sha, "size_bytes": size_bytes}]
        if cal_path is not None:
            inputs_audit.append({"role": "calibration", "path": str(cal_path), "sha256": _sha256_file(cal_path), "size_bytes": cal_path.stat().st_size})
        summary_cracks: List[Dict[str, Any]] = []
        for c in cracks_out:
            summary_cracks.append({
                "index": c["index"], "grade": c.get("grade"), "reportable": bool(c.get("reportable")),
                "blocked": bool(c.get("blocked")), "flags": list(c.get("flags") or []),
                "width_mm": c.get("width_mm"), "ci95_mm": c.get("ci95_mm"), "rel_ci95": c.get("rel_ci95"),
                "width_px": c.get("width_px", c.get("observed_width_px")), "snr": c.get("snr"),
                "contrast": c.get("contrast"), "contrast_ci95": c.get("contrast_ci95"),
                "contrast_source": c.get("contrast_source"),
                "length_mm": (c.get("length") or {}).get("corrected_mm") if isinstance(c.get("length"), dict) else c.get("length_detected_mm"),
            })
        audit = {
            "inputs": inputs_audit,
            "sensor": {"camera": cam_key, "distance_m": distance_m, "gsd_mm": round(float(gsd_mm), 5),
                       "sigma_px": round(float(sigma_px), 4), "sigma_source": sigma_source, "material": material,
                       "incidence_deg": float(incidence), "ortho_rectified": ortho_rectified,
                       "resample_kernel": resample, "speed_mps": float(speed), "exposure_s": exposure},
            "summary": {"n_cracks": len(cracks_out), "n_reportable": n_reportable, "n_blocked": n_blocked,
                        "gsd_mm": round(float(gsd_mm), 5), "sigma_px": round(float(sigma_px), 4), "material": material,
                        "camera": cam_key, "distance_m": distance_m, "contrast_source": contrast_source,
                        "cracks": summary_cracks},
            "flags": sorted(all_flags),
        }
        return ToolResult(payload=payload, audit=audit, warnings=warnings)

    # ================================================================ 5. generate_gauge
    def generate_gauge(self, args: Dict[str, Any]) -> ToolResult:
        from ortho_crack_metrology.target import crack_gauge_svg

        widths_raw = args.get("widths_mm")
        if widths_raw is None:
            widths = [0.2, 0.3, 0.5, 1.0, 2.0]
        else:
            if not isinstance(widths_raw, list) or not widths_raw:
                raise ToolInputError("INPUT_TYPE", "'widths_mm' must be a non-empty array of numbers")
            if len(widths_raw) > 12:
                raise ToolInputError("INPUT_OUT_OF_RANGE", f"'widths_mm' accepts at most 12 widths (got {len(widths_raw)})")
            widths = []
            for i, w in enumerate(widths_raw):
                if isinstance(w, bool) or not isinstance(w, (int, float)) or not math.isfinite(float(w)):
                    raise ToolInputError("INPUT_TYPE", f"'widths_mm[{i}]' must be a finite number (got {w!r})")
                if not (0.02 < float(w) <= 20):
                    raise ToolInputError("INPUT_OUT_OF_RANGE", f"'widths_mm[{i}]' must be > 0.02 and <= 20 mm (got {w!r})")
                widths.append(float(w))
        dpi = _num_arg(args, "dpi", 300, 4800, 1200.0)
        margin = _num_arg(args, "margin_mm", 0, 50, 12.0)
        label = bool(args.get("label", True))
        inline = bool(args.get("inline", True))
        try:
            svg = crack_gauge_svg(widths_mm=widths, dpi=float(dpi), margin_mm=float(margin), label=label)
        except ValueError as exc:
            raise ToolInputError("INPUT_OUT_OF_RANGE", str(exc)) from exc
        out_path = self.policy.resolve_output(args.get("output_path") or None, default_rel="crack_gauge.svg",
                                              extensions=GAUGE_EXTENSIONS, label="output_path")
        out_path.write_text(svg, encoding="utf-8")
        svg_bytes = svg.encode("utf-8")
        include_svg = inline and len(svg_bytes) <= MAX_INLINE_SVG_BYTES
        payload: Dict[str, Any] = {
            "ok": True, "tool": "metrology_generate_gauge", "package": _pkg(),
            "output_path": str(out_path),
            "bytes": len(svg_bytes),
            "svg_sha256": hashlib.sha256(svg_bytes).hexdigest(),
            "nominal_widths_mm": widths,
            "dpi": float(dpi),
            "pixels_per_line_at_dpi": {f"{w:g}": round(w / 25.4 * float(dpi), 2) for w in widths},
            "instructions": [
                "Print the SVG at 100 % scale (no 'fit to page') on a laser printer; measure the 50 mm scale bar with a ruler and record measured/50 as a scale correction.",
                "Place the sheet on the structure surface (same lighting/standoff as the survey) and photograph it with the survey camera settings.",
                "Sample one line profile across a gauge line (pixel offset s, value) into a CSV; prefer lines >= 0.3 mm on 600 dpi printers (0.1 mm is near the printer's dot limit).",
                "Calibrate: ortho-crack-metrology calibrate --profile profile.csv --camera <key> --material <m> --gsd <mm/px> --true-width <w> --resample bilinear --store calibration.json",
                "Then call metrology_measure_crack with calibration_path='calibration.json' so the calibrated contrast C and PSF sigma are applied.",
            ],
            "svg": svg if include_svg else None,
            "inline_omitted_reason": None if include_svg else ("inline=false" if not inline else f"SVG is {len(svg_bytes)} bytes (> {MAX_INLINE_SVG_BYTES} bytes) — read output_path"),
        }
        audit = {"inputs": [], "sensor": {"dpi": float(dpi), "widths_mm": widths},
                 "summary": {"output_path": str(out_path), "svg_sha256": payload["svg_sha256"], "widths_mm": widths}, "flags": []}
        return ToolResult(payload=payload, audit=audit)

    # ================================================================ 6. explain_uncertainty
    def explain_uncertainty(self, args: Dict[str, Any]) -> ToolResult:
        source: Optional[Dict[str, Any]] = None
        measurement: Optional[Dict[str, Any]] = None
        run_id = args.get("run_id")
        if run_id is not None:
            if not isinstance(run_id, str) or len(run_id.strip()) < 4:
                raise ToolInputError("INPUT_TYPE", "'run_id' must be a string (the audit.run_id of a measurement)")
            if self.audit is None or not getattr(self.audit, "enabled", False):
                raise ToolInputError("AUDIT_UNAVAILABLE", "this server has no audit log configured, so run_id lookups are not possible",
                                     hint="pass measurement=<the metrology_measure_crack payload> or flat fields instead")
            rec = self.audit.lookup(run_id)
            if rec is None:
                raise ToolInputError("RUN_ID_NOT_FOUND", f"no audit record with run_id {run_id!r}",
                                     hint="use the audit.run_id returned by metrology_measure_crack, or pass measurement / flat fields")
            if rec.get("tool") != "metrology_measure_crack":
                raise ToolInputError("RUN_ID_NOT_MEASUREMENT",
                                     f"run_id {run_id!r} belongs to {rec.get('tool')!r}, not to a crack measurement",
                                     hint="pass the run_id of a metrology_measure_crack call, or the measurement payload / flat fields")
            s = rec.get("summary") or {}
            measurement = {
                "inputs": {"gsd_mm": s.get("gsd_mm"), "sigma_px": s.get("sigma_px"), "material": s.get("material"),
                           "camera": s.get("camera"), "distance_m": s.get("distance_m"),
                           "contrast_source": s.get("contrast_source")},
                "cracks": s.get("cracks") or [],
            }
            source = {"type": "audit_log", "run_id": rec.get("run_id"), "seq": rec.get("seq"), "ts": rec.get("ts"),
                      "tool": rec.get("tool"), "result_digest": rec.get("result_digest")}
        elif isinstance(args.get("measurement"), dict):
            measurement = args["measurement"]
            if not isinstance(measurement.get("cracks"), list):
                raise ToolInputError("INPUT_TYPE", "'measurement.cracks' must be a list (pass the full metrology_measure_crack payload)")
            source = {"type": "measurement_payload"}
        elif args.get("grade") is not None:
            grade = str(args.get("grade")).upper()
            if grade not in ("A", "B", "C", "UNRESOLVABLE"):
                raise ToolInputError("INPUT_OUT_OF_RANGE", f"'grade' must be A, B, C or UNRESOLVABLE (got {args.get('grade')!r})")
            flags = args.get("flags") if isinstance(args.get("flags"), list) else []
            crack = {
                "index": 0, "grade": grade,
                "width_mm": _num_arg(args, "width_mm", 0, 10000, None, exclusive_lo=True),
                "ci95_mm": _num_arg(args, "ci95_mm", 0, 10000, None),
                "width_px": _num_arg(args, "width_px", 0, 10000, None, exclusive_lo=True),
                "snr": _num_arg(args, "snr", 0, 1e6, None),
                "contrast": _num_arg(args, "contrast", 0, 2.0, None, exclusive_lo=True),
                "contrast_ci95": _num_arg(args, "contrast_ci95", 0, 2.0, None),
                "contrast_source": args.get("contrast_source"),
                "flags": [str(f) for f in flags],
                "reportable": None,
            }
            if crack["reportable"] is None:
                crack["reportable"] = bool(grade in ("A", "B") and (crack["width_px"] is None or crack["width_px"] >= NYQUIST_MIN_WIDTH_PX) and grade != "UNRESOLVABLE" and crack["width_mm"] is not None)
            measurement = {
                "inputs": {"gsd_mm": _num_arg(args, "gsd_mm", 0, 1000, None, exclusive_lo=True), "sigma_px": _num_arg(args, "sigma_px", 0, 50, None, exclusive_lo=True),
                           "material": args.get("material"), "camera": args.get("camera"),
                           "distance_m": _num_arg(args, "distance_m", 0, 2000, None, exclusive_lo=True)},
                "cracks": [crack],
            }
            source = {"type": "flat_fields"}
        else:
            raise ToolInputError("INPUT_REQUIRED", "nothing to explain",
                                 hint="pass run_id (from metrology_measure_crack), or measurement=<its payload>, or flat fields including grade")

        explanation = explain_measurement_payload(measurement, source=source)
        explanation["ok"] = True
        explanation["tool"] = "metrology_explain_uncertainty"
        explanation["package"] = _pkg()
        flags = list(explanation.get("summary", {}).get("flags") or explanation.get("flags") or [])
        audit = {
            "inputs": [],
            "sensor": {},
            "summary": {"source": source.get("type") if source else None, "run_id": (source or {}).get("run_id"),
                        "grade": explanation.get("grade"), "reportable": explanation.get("reportable"),
                        "n_cracks": explanation.get("summary", {}).get("n_cracks", 1)},
            "flags": flags,
        }
        return ToolResult(payload=explanation, audit=audit)
