"""JSON Schemas and descriptions for the six MCP tools.

Descriptions are written for an LLM agent: they state when to call the tool,
what the numbers mean and what the tool refuses to return.
"""
from __future__ import annotations

from typing import Any, Dict, List

CAMERA_DOC = (
    "Camera module key or alias: dji_m4e_wide (alias m4e_wide), dji_m4e_medium_tele, dji_m4e_tele, "
    "skydio_x10_wide, skydio_x10_narrow, skydio_x10_tele. Call metrology_list_sensors for the specs."
)


def _camera_prop(description: str = CAMERA_DOC) -> Dict[str, Any]:
    return {"type": "string", "minLength": 1, "description": description}


TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "metrology_list_sensors": {
        "type": "object",
        "properties": {
            "platform": {"type": "string", "description": "Optional filter: 'DJI Matrice 4E' or 'Skydio X10' (case-insensitive substring match)."},
            "include_notes": {"type": "boolean", "default": True, "description": "Include per-module notes and provenance strings."},
        },
    },
    "metrology_compute_gsd": {
        "type": "object",
        "properties": {
            "camera": _camera_prop(),
            "distance_m": {"type": "number", "exclusiveMinimum": 0, "maximum": 2000, "description": "Slant/nadir distance from camera to surface in metres."},
            "incidence_deg": {"type": "number", "minimum": 0, "exclusiveMaximum": 88, "default": 0, "description": "Angle between the optical axis and the surface normal (0 = nadir)."},
            "speed_mps": {"type": "number", "minimum": 0, "maximum": 30, "default": 0, "description": "Flight speed for motion-blur PSF (0 = hover)."},
            "exposure_s": {"type": "number", "exclusiveMinimum": 0, "maximum": 2, "description": "Shutter time in seconds; default = camera hover exposure (1/500 mechanical, 1/1000 electronic). Must be >= the camera's shortest shutter."},
            "aperture": {"type": "number", "minimum": 0.5, "maximum": 32, "description": "f-number; default = the camera's nominal aperture. Must be inside the module's aperture range."},
            "resample": {"type": "string", "enum": ["bilinear", "bicubic", "none", "nearest"], "default": "bilinear", "description": "Metashape orthomosaic resampling kernel (bilinear is the Metashape default)."},
            "ortho_scale": {"type": "number", "minimum": 1, "maximum": 8, "default": 1, "description": "Ortho pixel / native pixel scale (>= 1)."},
            "target_width_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 100, "description": "Optional crack width to grade against the computed GSD/PSF (adds a grade + Nyquist block)."},
        },
        "required": ["camera", "distance_m"],
    },
    "metrology_plan_flight": {
        "type": "object",
        "properties": {
            "width_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 50, "description": "Target (smallest) crack width to detect/measure, in mm."},
            "grade": {"type": "string", "enum": ["A", "B", "C"], "default": "B", "description": "Wanted measurement grade: A = width >= 3 px and PSF FWHM <= 0.9 x width (contrast-independent), B = width >= 1 px (sub-pixel area method, minimum for a reportable width), C = detection only."},
            "camera": _camera_prop("Optional camera key/alias; omit to plan for all six modules."),
            "speed_mps": {"type": "number", "minimum": 0, "maximum": 20, "default": 1.0, "description": "Assumed flight speed."},
            "exposure_s": {"type": "number", "exclusiveMinimum": 0, "maximum": 2, "description": "Assumed shutter time (default = camera hover exposure)."},
            "aperture": {"type": "number", "minimum": 0.5, "maximum": 32, "description": "Optional f-number override (inside the module's range)."},
            "material": {"type": "string", "enum": ["concrete", "steel", "generic"], "default": "concrete"},
            "safety_factor": {"type": "number", "minimum": 0.5, "maximum": 0.95, "default": 0.85, "description": "Recommended distance = safety_factor x min(geometry, hover-optics) limit, floored at the camera's closest focus."},
        },
        "required": ["width_mm"],
    },
    "metrology_measure_crack": {
        "type": "object",
        "properties": {
            "image_path": {"type": "string", "minLength": 1, "description": "Image file inside the server's allowed roots (.png/.jpg/.tif/.bmp/.webp). Symlinks and paths outside the roots are rejected."},
            "gsd_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 1000, "description": "Ortho GSD in mm/px. Optional when camera + distance_m are given (derived from the camera model) or the image is a GeoTIFF with a world file."},
            "camera": _camera_prop("Optional: camera module used to derive GSD and the PSF sigma when gsd_mm / sigma_px are not given."),
            "distance_m": {"type": "number", "exclusiveMinimum": 0, "maximum": 2000, "description": "Shooting distance in m (used with camera)."},
            "speed_mps": {"type": "number", "minimum": 0, "maximum": 30, "default": 0, "description": "Flight speed for the motion-blur PSF (with camera + distance)."},
            "exposure_s": {"type": "number", "exclusiveMinimum": 0, "maximum": 2, "description": "Shutter time for the PSF model (with camera + distance)."},
            "aperture": {"type": "number", "minimum": 0.5, "maximum": 32, "description": "f-number override (inside the module's range)."},
            "sigma_px": {"type": "number", "exclusiveMinimum": 0.05, "maximum": 50, "description": "Total Gaussian-equivalent PSF sigma in pixels (overrides the camera model)."},
            "incidence_deg": {"type": "number", "minimum": 0, "exclusiveMaximum": 88, "default": 0, "description": "Angle to the surface normal for raw oblique frames (0 = orthorectified / nadir)."},
            "ortho_rectified": {"type": "boolean", "default": True, "description": "True for a Metashape orthomosaic; False for a raw oblique frame (per-point oblique width correction)."},
            "tilt_axis_deg": {"type": "number", "default": 0, "description": "Image direction of the foreshortened (tilt) axis for raw oblique frames."},
            "material": {"type": "string", "enum": ["concrete", "steel", "generic"], "default": "concrete"},
            "resample_kernel": {"type": "string", "enum": ["bilinear", "bicubic", "none"], "default": "bilinear", "description": "How the ortho was resampled (Metashape: bilinear)."},
            "contrast_fixed": {"type": "number", "exclusiveMinimum": 0.05, "maximum": 1.5, "description": "Calibrated intrinsic contrast C (from a known-width gauge). Overrides the material prior."},
            "calibration_path": {"type": "string", "description": "Optional calibration.json produced by `ortho-crack-metrology calibrate` (inside the allowed roots); the newest record for this camera/material is applied."},
            "max_cracks": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
            "min_length_px": {"type": "number", "minimum": 5, "maximum": 5000, "default": 24, "description": "Minimum skeleton length (px) for a crack candidate."},
            "include_points": {"type": "boolean", "default": False, "description": "Include the per-profile-point table (large; off by default)."},
            "save_overlay": {"type": "boolean", "default": True, "description": "Write an annotated overlay PNG (polyline + width label) into the output root."},
            "overlay_path": {"type": "string", "description": "Optional overlay output path inside the output roots (default: <output_root>/metrology_out/<image>_overlay.png)."},
            "report_json_path": {"type": "string", "description": "Optional path inside the output roots to write the full JSON result."},
        },
        "required": ["image_path"],
    },
    "metrology_generate_gauge": {
        "type": "object",
        "properties": {
            "widths_mm": {"type": "array", "minItems": 1, "maxItems": 12, "items": {"type": "number", "exclusiveMinimum": 0.02, "maximum": 20},
                          "description": "Line widths (mm) to print; default [0.2, 0.3, 0.5, 1.0, 2.0]."},
            "dpi": {"type": "number", "minimum": 300, "maximum": 4800, "default": 1200, "description": "Printer resolution for the px annotations (geometry is in mm)."},
            "label": {"type": "boolean", "default": True, "description": "Print width labels next to the lines."},
            "margin_mm": {"type": "number", "minimum": 0, "maximum": 50, "default": 12},
            "output_path": {"type": "string", "description": "SVG output path inside the output roots (default <output_root>/crack_gauge.svg)."},
            "inline": {"type": "boolean", "default": True, "description": "Include the SVG markup in the response (when <= 64 KB)."},
        },
    },
    "metrology_explain_uncertainty": {
        "type": "object",
        "properties": {
            "run_id": {"type": "string", "minLength": 4, "description": "run_id returned by an earlier metrology_measure_crack call (audit log lookup)."},
            "measurement": {"type": "object", "description": "The full payload returned by metrology_measure_crack (cracks[] with width_mm / ci95_mm / grade ...)."},
            "grade": {"type": "string", "enum": ["A", "B", "C", "UNRESOLVABLE"], "description": "Grade of a single result when not using run_id / measurement."},
            "width_mm": {"type": "number"},
            "ci95_mm": {"type": "number"},
            "width_px": {"type": "number"},
            "snr": {"type": "number"},
            "contrast": {"type": "number"},
            "contrast_ci95": {"type": "number"},
            "contrast_source": {"type": "string", "description": "e.g. 'material prior', 'calibrated'."},
            "gsd_mm": {"type": "number"},
            "sigma_px": {"type": "number"},
            "material": {"type": "string"},
            "camera": {"type": "string"},
            "distance_m": {"type": "number"},
            "flags": {"type": "array", "items": {"type": "string"}},
        },
        "anyOf": [
            {"required": ["run_id"]},
            {"required": ["measurement"]},
            {"required": ["grade"]},
        ],
    },
}

TOOL_META: List[Dict[str, Any]] = [
    {
        "name": "metrology_list_sensors",
        "title": "List drone camera modules (official vs derived specs)",
        "description": (
            "Return the camera modules modelled by ortho-crack-metrology — DJI Matrice 4E (wide, medium tele, tele) and "
            "Skydio X10 (wide, medium/narrow, telephoto) — with every field split into OFFICIAL manufacturer specs and "
            "DERIVED values (pixel pitch, crop factor, focal length solved from the FOV, equivalent focal), each with its "
            "source. Call this before quoting any camera specification so derived numbers are never presented as official."),
        "read_only": True, "destructive": False, "idempotent": True, "open_world": False,
    },
    {
        "name": "metrology_compute_gsd",
        "title": "Compute GSD, PSF budget and Nyquist/grade limits",
        "description": (
            "Compute the ground sample distance (mm/px), the full PSF sigma budget (diffraction + lens + pixel + motion "
            "+ resampling), PSF FWHM in px and mm, effective GSD, and the Nyquist / grade thresholds for one camera at a "
            "given distance, incidence angle, speed and shutter. Pass target_width_mm to also get the nominal grade "
            "(A/B/C/UNRESOLVABLE) and whether the guardrail would consider that width reportable. Deterministic; no "
            "measurement is performed."),
        "read_only": True, "destructive": False, "idempotent": True, "open_world": False,
    },
    {
        "name": "metrology_plan_flight",
        "title": "Plan an inspection flight for a target crack width and grade",
        "description": (
            "Reverse the metrology model: for a target crack width (mm) and grade (A/B/C) return, per camera module, the "
            "maximum distance from geometry and from the optics/PSF budget, the maximum distance at the assumed speed, the "
            "recommended standoff (85 % of the hover limit, >= min focus), the GSD and crack width in px there, the "
            "longest shutter that keeps the grade at that speed, the fastest safe speed, and flags (not_achievable_optics, "
            "needs_fast_shutter, slow_down, motion_blur_limited, diffraction_notable, min_focus). A recommendation field "
            "picks the best feasible module."),
        "read_only": True, "destructive": False, "idempotent": True, "open_world": False,
    },
    {
        "name": "metrology_measure_crack",
        "title": "Measure crack width/length in an image (with guardrail + overlay)",
        "description": (
            "Detect and measure cracks in an orthomosaic patch (or raw oblique frame) inside the allowed roots. Returns, "
            "per crack: grade (A/B/C/UNRESOLVABLE), blur-invariant width_mm_corrected with a 95 % CI (±mm, ci_low/ci_high), "
            "the naive FWHM width for comparison, length, SNR, contrast, and PNG overlay path. GUARDRAIL: when a crack is "
            "sub-Nyquist (width_px < 1.0), grade C (detection only) or UNRESOLVABLE, NO mm width is returned (all "
            "width_mm* fields are null and a blocked flag is set) and a re-shoot plan (recommended distance/shutter/speed) "
            "is attached — never invent or convert a width for blocked cracks. Every call is appended to a hash-chained "
            "audit log and returns an audit.run_id. Pass camera + distance_m (and speed/exposure) to derive GSD and PSF "
            "from the sensor model, or give gsd_mm + sigma_px / calibration_path directly."),
        "read_only": False, "destructive": False, "idempotent": True, "open_world": False,
    },
    {
        "name": "metrology_generate_gauge",
        "title": "Generate a printable crack-width calibration gauge (SVG)",
        "description": (
            "Create a print-at-100 % SVG sheet with horizontal lines of exactly known width (mm), a 50 mm scale bar and "
            "a 10 mm check square. Photograph it on the structure surface from the survey position, sample a normal "
            "profile across a line and calibrate the PSF sigma and the material contrast C with "
            "`ortho-crack-metrology calibrate`; then pass calibration_path to metrology_measure_crack. The SVG is "
            "written inside the output roots and also returned inline."),
        "read_only": False, "destructive": False, "idempotent": True, "open_world": False,
    },
    {
        "name": "metrology_explain_uncertainty",
        "title": "Explain a measurement: evidence, uncertainty budget, limits, what not to claim",
        "description": (
            "Turn a metrology_measure_crack result into an audit summary an agent can explain to a person without "
            "hallucinating: verdict / confidence, what the number physically means (blur-invariant equivalent width vs "
            "naive FWHM bias), the evidence, the uncertainty budget in mm and % of the width, limitations, recommended "
            "next actions (with ready-to-call tool suggestions), and an explicit do_not_claim list (e.g. structural "
            "safety, exactness, sub-Nyquist widths). Input: run_id from an earlier measurement (looked up in the audit "
            "log), or the full measurement payload, or flat fields with at least grade."),
        "read_only": True, "destructive": False, "idempotent": True, "open_world": False,
    },
]
