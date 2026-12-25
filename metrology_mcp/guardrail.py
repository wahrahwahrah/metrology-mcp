"""Hallucination guardrail, re-shoot planner and explanation builder for crack measurements.

Guardrail policy
----------------
A width in millimetres is **reportable** only when the package grade is ``A`` or
``B`` **and** the corrected width spans at least ``NYQUIST_MIN_WIDTH_PX = 1.0``
pixel (the grade-B measurement floor: a feature thinner than one pixel is
under-sampled for a width claim).  Otherwise:

* ``grade == "UNRESOLVABLE"`` → flag ``UNRESOLVABLE``, withhold every mm value;
* ``width_px < 1.0`` → flag ``SUB_NYQUIST``, withhold every mm value;
* ``grade == "C"`` (e.g. SNR between 2.5 and 3.5) → flag ``DETECTION_ONLY``, withhold.

For a blocked crack the tool returns **no** ``width_mm*`` field at all (not even
the naive FWHM width — it is biased and would be quoted as if it were a
measurement), only the observed pixel width, the measured grade and a
:func:`build_reshoot_plan` telling the agent how much closer to fly (with
camera-specific recommended standoff and shutter, computed by the package's
planner from the *assumed* width ``observed_px × GSD``).

:func:`explain_uncertainty` turns a measurement into a structured audit summary
(what the number means, its uncertainty budget, limitations, recommended
actions and the claims the agent must not make).
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from ortho_crack_metrology import __version__ as ORTHO_VERSION
from ortho_crack_metrology.orthomosaic_error import combine_uncertainty
from ortho_crack_metrology.planner import plan_camera
from ortho_crack_metrology.sensors import GRADE_MIN_PIXELS, get_camera, list_cameras

NYQUIST_MIN_WIDTH_PX = 1.0
GRADE_ORDER = {"A": 3, "B": 2, "C": 1, "UNRESOLVABLE": 0}
GUARDRAIL_POLICY = (
    "A width in mm is reportable only when the measurement grade is A or B AND the corrected width is >= "
    f"{NYQUIST_MIN_WIDTH_PX:g} px (the grade-B measurement floor). Grade C is detection-only, and UNRESOLVABLE "
    "or sub-Nyquist widths are withheld: no mm value is returned for them, only the observed pixel width and a "
    "re-shoot plan."
)
GRADE_RULE_TEXT = {
    "A": "width >= 3 px, PSF FWHM <= 0.9 x width, SNR >= 5",
    "B": "width >= 1 px, SNR >= 3.5 (sub-pixel blur-invariant area method; contrast-dependent)",
    "C": "width >= 0.5 px — detection only, wide confidence interval (guardrail withholds a firm width)",
    "UNRESOLVABLE": "below the detection limits (width < 0.5 px or SNR < 2.5) — no width can be stated",
}

LIMITATIONS = [
    "Synthetic forward-model validation: real orthomosaics add multi-image blending, JPEG compression, lens-distortion residuals and seams.",
    "Sub-pixel widths (grade B) depend on the material contrast C; the default priors are broad (about +/-26 % at 95 %). Calibrate C with the printed gauge for tighter intervals.",
    "False positives (weld seams, form-tie lines, cables, shadows) are not modelled — mask such areas before measuring.",
    "Planar ortho projection only; rolling-shutter skew is not modelled (only exposure-time motion blur).",
    "Grades, distances and shutter recommendations are model predictions with stated assumptions (3 % texture noise, contrast 0.76 nominal SNR).",
    "This is image metrology, not a structural safety assessment: crack width alone does not establish severity or code compliance.",
]
DO_NOT_CLAIM = [
    "Do not report a single width without its 95 % CI and its grade.",
    "Do not present width_mm_corrected as exact: model form error (~3 %) and GSD uncertainty (1.5 %) remain even when the CI is small.",
    "Do not quote the naive FWHM width (width_mm_naive) as the crack width — it is biased by the PSF and GSD; it is returned for comparison only.",
    "Do not compare widths measured at different GSD / PSF with the naive threshold method.",
    "Do not infer structural safety, severity, repair need or code compliance from this measurement alone — that needs an engineer's assessment.",
    "Do not round a sub-pixel estimate to a 'clean' number (e.g. '0.5 mm') and drop the interval.",
]
BLOCKED_DO_NOT_CLAIM = [
    "Do not state ANY crack width in mm for this crack: the guardrail withheld it because the feature is sub-Nyquist / detection-only / unresolvable.",
    "Do not convert the observed pixel width to mm and present it as a measurement — it is an upper-bound observation for planning only.",
    "Do not say 'the crack is about X mm' from this result; say that the image cannot resolve the width and describe the re-shoot plan.",
]


def _finite(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _r(v: Any, nd: int = 4) -> Optional[float]:
    f = _finite(v)
    return None if f is None else round(f, nd)


# --------------------------------------------------------------------------- guardrail
def assess_crack(crack: Dict[str, Any]) -> Dict[str, Any]:
    """Apply the guardrail policy to one crack dict (``measurement_to_jsonable``-style keys)."""
    grade = str(crack.get("grade", "UNRESOLVABLE")).upper()
    w_px = _finite(crack.get("width_px_corrected"))
    snr = _finite(crack.get("snr"))
    ci = _finite(crack.get("width_ci95_mm"))
    w_mm = _finite(crack.get("width_mm_corrected"))
    flags: List[str] = []
    blocked = False
    if grade == "UNRESOLVABLE" or w_px is None or w_mm is None:
        blocked = True
        flags.append("UNRESOLVABLE")
    if w_px is not None and w_px < NYQUIST_MIN_WIDTH_PX:
        blocked = True
        if "SUB_NYQUIST" not in flags:
            flags.append("SUB_NYQUIST")
    if grade == "C" and "SUB_NYQUIST" not in flags:
        blocked = True
        flags.append("DETECTION_ONLY")
    elif grade == "C":
        flags.append("DETECTION_ONLY")
    if not blocked:
        if ci is not None and w_mm and ci / w_mm > 0.25:
            flags.append("WIDE_CI")
        if snr is not None and snr < 5.0 and grade == "B":
            flags.append("MODERATE_SNR")
    return {
        "reportable": not blocked,
        "blocked": blocked,
        "flags": flags,
        "grade_measured": grade,
        "observed_width_px": _r(w_px, 3),
        "policy": GUARDRAIL_POLICY,
    }


def shape_crack_payload(crack: Dict[str, Any], guard: Dict[str, Any]) -> Dict[str, Any]:
    """Build the agent-facing crack record: numbers when reportable, withheld when blocked."""
    grade = str(crack.get("grade", "UNRESOLVABLE")).upper()
    w_px = _finite(crack.get("width_px_corrected"))
    snr = _finite(crack.get("snr"))
    contrast = _finite(crack.get("contrast"))
    contrast_ci = _finite(crack.get("contrast_ci95"))
    n_points = crack.get("n_points")
    psf = _finite(crack.get("psf_fwhm_px"))
    gsd = _finite(crack.get("gsd_mm"))
    sigma = _finite(crack.get("sigma_px"))
    w_mm = _finite(crack.get("width_mm_corrected"))
    ci = _finite(crack.get("width_ci95_mm"))
    w_naive = _finite(crack.get("width_mm_naive"))
    len_corr = _finite(crack.get("length_mm_corrected"))
    len_naive = _finite(crack.get("length_mm_naive"))
    flags = list(guard.get("flags", []))

    if guard.get("reportable") and w_mm is not None and ci is not None:
        low = max(0.0, w_mm - ci)
        high = w_mm + ci
        bias = round(100.0 * (w_naive - w_mm) / w_mm, 1) if (w_naive is not None and w_mm > 0) else None
        out: Dict[str, Any] = {
            "index": crack.get("index", 0),
            "grade": grade,
            "grade_rule": GRADE_RULE_TEXT.get(grade, ""),
            "reportable": True,
            "blocked": False,
            "flags": flags,
            "width_mm": round(w_mm, 4),
            "width_mm_corrected": round(w_mm, 4),
            "ci95_mm": round(ci, 4),
            "ci_low_mm": round(low, 4),
            "ci_high_mm": round(high, 4),
            "rel_ci95": _r(crack.get("width_rel_ci95"), 3),
            "width_mm_naive": None if w_naive is None else round(w_naive, 4),
            "naive_minus_corrected_pct": bias,
            "width_px": _r(w_px, 3),
            "snr": _r(snr, 2),
            "contrast": _r(contrast, 3),
            "contrast_ci95": _r(contrast_ci, 3),
            "n_profile_points": n_points,
            "psf_fwhm_px": _r(psf, 3),
            "gsd_mm": _r(gsd, 4),
            "sigma_px": _r(sigma, 3),
            "length": {
                "corrected_mm": _r(len_corr, 2),
                "corrected_px": _r(crack.get("length_px_corrected"), 1),
                "naive_mm": _r(len_naive, 2),
            },
            "report_sentence": (
                f"Measured crack width {w_mm:.3f} mm (95% CI {low:.3f}-{high:.3f} mm, grade {grade}). "
                + (f"The naive FWHM threshold reads {w_naive:.3f} mm ({bias:+.1f}% vs corrected) and should not be quoted. "
                   if w_naive is not None and bias is not None else "")
                + (f"Length {len_corr:.1f} mm (sub-pixel centreline)." if len_corr is not None else "")
            ).strip(),
        }
        return out

    reasons = [f for f in flags if f in ("UNRESOLVABLE", "SUB_NYQUIST", "DETECTION_ONLY")] or ["UNRESOLVABLE"]
    return {
        "index": crack.get("index", 0),
        "grade": grade,
        "grade_rule": GRADE_RULE_TEXT.get(grade, ""),
        "reportable": False,
        "blocked": True,
        "blocked_reasons": reasons,
        "flags": flags,
        "width_mm": None,
        "width_mm_corrected": None,
        "ci95_mm": None,
        "ci_low_mm": None,
        "ci_high_mm": None,
        "width_mm_naive": None,
        "naive_withheld": True,
        "observed_width_px": _r(w_px, 3),
        "snr": _r(snr, 2),
        "contrast": _r(contrast, 3),
        "contrast_ci95": _r(contrast_ci, 3),
        "n_profile_points": n_points,
        "psf_fwhm_px": _r(psf, 3),
        "gsd_mm": _r(gsd, 4),
        "sigma_px": _r(sigma, 3),
        "length_detected_mm": _r(len_corr, 2),
        "length_note": "Length comes from the detection skeleton only; do not quote it as a verified length while the width is blocked.",
        "message": (
            "GUARDRAIL: no firm crack width is reported for this crack "
            f"(grade {grade}; observed width {('%.2f' % w_px) if w_px is not None else 'n/a'} px; reasons: {', '.join(reasons)}). "
            "Do not convert the pixel width to mm and quote it; describe it as not resolvable in this image and attach the re-shoot plan."
        ),
    }


# --------------------------------------------------------------------------- re-shoot plan
def build_reshoot_plan(observed_w_px: float, gsd_mm: float, *, camera: Optional[str] = None,
                       distance_m: Optional[float] = None, speed_mps: float = 1.0,
                       exposure_s: Optional[float] = None, material: str = "concrete") -> Dict[str, Any]:
    """Recompute the flight plan (distance / shutter / speed) so the feature spans >= 1 px and 2 px."""
    w_px = max(float(observed_w_px), 1e-3)
    target_mm = round(max(w_px * float(gsd_mm), 0.05), 3)
    cam_keys: List[str]
    if camera:
        try:
            cam_keys = [get_camera(camera).key]
        except KeyError:
            cam_keys = [c.key for c in list_cameras()]
    else:
        cam_keys = [c.key for c in list_cameras()]
    rows: List[Dict[str, Any]] = []
    for grade in ("B", "A"):
        for key in cam_keys:
            cam = get_camera(key)
            try:
                p = plan_camera(cam, target_mm, grade, material=material, speed_mps=speed_mps, exposure_s=exposure_s)
            except Exception as exc:  # pragma: no cover - planner ValueError
                rows.append({"camera": key, "grade": grade, "feasible": False, "error": str(exc)})
                continue
            rec_d = _finite(p.get("recommended_distance_m"))
            grade_at = str(p.get("grade_at_recommended") or "UNRESOLVABLE")
            flags = list(p.get("flags") or [])
            feasible = bool(
                rec_d is not None and rec_d > 0
                and GRADE_ORDER.get(grade_at, 0) >= GRADE_ORDER.get(grade, 0)
                and not ({"not_achievable_optics", "min_focus"} & set(flags))
            )
            rows.append({
                "camera": key,
                "camera_name": cam.name,
                "grade": grade,
                "feasible": feasible,
                "recommended_distance_m": _r(rec_d, 3),
                "recommended_gsd_mm": _r(p.get("recommended_gsd_mm"), 4),
                "recommended_width_px": _r(p.get("recommended_width_px"), 2),
                "max_distance_geometry_m": _r(p.get("max_distance_geometry_m"), 2),
                "max_distance_optics_m": _r(p.get("max_distance_optics_m"), 2),
                "max_distance_at_speed_m": _r(p.get("max_distance_model_m"), 2),
                "recommended_shutter_text": p.get("required_shutter_text"),
                "recommended_exposure_s": _r(p.get("required_exposure_s"), 6),
                "max_speed_default_exposure_mps": _r(p.get("max_speed_default_exposure_mps"), 2),
                "min_focus_m": p.get("min_focus_m"),
                "grade_at_recommended": grade_at,
                "flags": flags,
            })

    def sort_key(r: Dict[str, Any]):
        grade_rank = 0 if r.get("grade") == "B" else 1  # grade B (the minimum reportable grade) first
        feasible_rank = 0 if r.get("feasible") else 1
        dist = r.get("recommended_distance_m") or -1.0
        return (grade_rank, feasible_rank, -dist, r.get("camera", ""))

    rows.sort(key=sort_key)
    feasible_b = [r for r in rows if r.get("grade") == "B" and r.get("feasible")]
    hint = None
    best = feasible_b[0] if feasible_b else None
    if best is not None:
        hint = (f"Re-shoot from <= {best['recommended_distance_m']} m with {best['camera']} (grade B at "
                f"{best['recommended_width_px']} px, GSD {best['recommended_gsd_mm']} mm/px, shutter {best['recommended_shutter_text']}).")
    closer = {}
    if distance_m is not None and _finite(distance_m) and distance_m > 0:
        d = float(distance_m)
        closer = {
            "current_distance_m": round(d, 3),
            "max_distance_for_1px_m": round(d * w_px / 1.0, 3),
            "max_distance_for_2px_m": round(d * w_px / 2.0, 3),
        }
    return {
        "assumed_target_width_mm": target_mm,
        "assumed_width_note": "assumed = observed pixel width x GSD, for planning only — NOT a measurement; do not report it as the crack width",
        "observed_width_px": _r(w_px, 3),
        "gsd_mm": _r(gsd_mm, 4),
        "closer_factor_for_1px": round(1.0 / w_px, 2),
        "closer_factor_for_2px": round(2.0 / w_px, 2),
        "distance_hints": closer,
        "recommendation": hint,
        "plans": rows,
        "notes": [
            "recommended_distance_m is 85% of the hover (optics) limit at the assumed speed/exposure; max_distance_at_speed_m includes motion blur.",
            "feasible = the requested grade is reached at the recommended standoff (not_achievable_optics / min_focus clear).",
            "Verify the aircraft stays at or above the legal minimum altitude for the site; min_focus_m is the camera's closest focus.",
        ],
    }


# --------------------------------------------------------------------------- explanation
def _static_limits() -> List[str]:
    return list(LIMITATIONS)


def explain_crack(info: Dict[str, Any], *, source: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Structured audit summary for one crack (works for reportable and blocked results)."""
    grade = str(info.get("grade") or "UNRESOLVABLE").upper()
    reportable = info.get("reportable")
    w_px = _finite(info.get("width_px"))
    if reportable is None:
        reportable = grade in ("A", "B") and (w_px is None or w_px >= NYQUIST_MIN_WIDTH_PX) and grade != "UNRESOLVABLE"
    blocked = not reportable
    flags = list(info.get("flags") or [])
    if blocked and not any(f in flags for f in ("UNRESOLVABLE", "SUB_NYQUIST", "DETECTION_ONLY")):
        flags.append("UNRESOLVABLE" if grade == "UNRESOLVABLE" else ("SUB_NYQUIST" if (w_px is not None and w_px < NYQUIST_MIN_WIDTH_PX) else "DETECTION_ONLY"))
    confidence = {"A": "high", "B": "moderate", "C": "low (detection only)", "UNRESOLVABLE": "none"}.get(grade, "unknown")
    w_mm = _finite(info.get("width_mm"))
    ci = _finite(info.get("ci95_mm"))
    snr = _finite(info.get("snr"))
    contrast = _finite(info.get("contrast"))
    contrast_ci = _finite(info.get("contrast_ci95"))
    contrast_source = info.get("contrast_source")
    gsd = _finite(info.get("gsd_mm"))
    sigma = _finite(info.get("sigma_px"))
    material = info.get("material")
    camera = info.get("camera")
    distance = _finite(info.get("distance_m"))

    evidence: Dict[str, Any] = {k: _r(v, 4) if isinstance(v, (int, float)) and not isinstance(v, bool) else v
                                for k, v in {
                                    "grade": grade, "reportable": reportable, "width_mm": w_mm, "ci95_mm": ci,
                                    "rel_ci95": info.get("rel_ci95"), "width_px": w_px, "snr": snr,
                                    "contrast": contrast, "contrast_ci95": contrast_ci, "contrast_source": contrast_source,
                                    "gsd_mm": gsd, "sigma_px": sigma, "material": material, "camera": camera,
                                    "distance_m": distance, "flags": flags,
                                }.items() if v is not None}

    out: Dict[str, Any] = {"grade": grade, "confidence": confidence, "reportable": bool(reportable), "blocked": bool(blocked),
                           "flags": flags, "evidence": evidence}

    if reportable and w_mm is not None and ci is not None:
        low = max(0.0, w_mm - ci)
        high = w_mm + ci
        out["headline"] = f"Grade {grade} measurement: {w_mm:.3f} mm (95% CI {low:.3f}-{high:.3f} mm, ±{ci:.3f} mm)."
        out["what_the_number_means"] = (
            "width_mm is the blur-invariant equivalent width: the integrated linear-light luminance deficit of the crack "
            "profile divided by the intrinsic contrast C (w = E / C). Optical blur and Metashape's bilinear resampling "
            "conserve that integral, so the estimator stays consistent across GSD (0.05 to 3 mm/px in the benchmark) "
            "where a half-depth (FWHM) threshold saturates at the PSF width and over-reads sub-pixel cracks by tens to "
            "hundreds of percent. width_mm_naive is the FWHM comparison value only. ci95_mm combines profile noise and "
            "contrast uncertainty with systematic terms: GSD 1.5 %, model form error 3 %.")
    elif blocked:
        reason_txt = {
            "UNRESOLVABLE": "the feature is below the detection limits (width < 0.5 px or SNR < 2.5)",
            "SUB_NYQUIST": f"the corrected width ({('%.2f' % w_px) if w_px is not None else 'n/a'} px) is below the 1.0 px measurement floor — a feature thinner than a pixel is under-sampled for a width claim",
            "DETECTION_ONLY": "the package graded this crack C (detection only; e.g. SNR 2.5-3.5)",
        }
        reason_key = next((f for f in ("UNRESOLVABLE", "SUB_NYQUIST", "DETECTION_ONLY") if f in flags), "UNRESOLVABLE")
        out["headline"] = (
            f"No reportable width: {reason_txt.get(reason_key, reason_txt['UNRESOLVABLE'])}. "
            "The guardrail withheld every mm value; re-shoot closer (see recommended_actions).")
        out["what_the_number_means"] = (
            "The measurement exists only as a detection: the observed pixel width (width_px / observed_width_px) is the "
            "width of the profile deficit in the image, not a calibrated crack width in millimetres. Converting it with "
            "the GSD would still be a sub-Nyquist estimate whose error is not bounded by a credible interval, so the "
            "guardrail withholds it. The naive FWHM value is withheld too because it is the most biased number of all "
            "at this scale.")
    else:
        out["headline"] = f"Grade {grade} result without a full width / CI pair in the input; numbers are incomplete."
        out["what_the_number_means"] = (
            "Pass the full measurement payload (or the fields width_mm, ci95_mm, grade, width_px) to get the complete explanation.")

    # uncertainty budget (only when the numbers allow it)
    if reportable and w_mm is not None and ci is not None and w_mm > 0:
        syst = w_mm * math.sqrt(0.015 ** 2 + 0.03 ** 2)
        stat = math.sqrt(max(ci ** 2 - syst ** 2, 0.0))
        budget = combine_uncertainty(w_mm, stat, rel_gsd=0.015, rel_model=0.03)
        out["uncertainty_budget"] = {
            "total_ci95_mm": _r(budget.total_ci95_mm, 4),
            "components_mm": {"stat_profile_and_contrast": _r(budget.terms["stat"], 4),
                              "gsd_1.5pct": _r(budget.terms["gsd"], 4),
                              "model_form_3pct": _r(budget.terms["model"], 4)},
            "components_pct_of_width": {"stat_profile_and_contrast": round(100 * budget.terms["stat"] / w_mm, 1),
                                        "gsd_1.5pct": 1.5, "model_form_3pct": 3.0},
            "note": ("'stat' includes the per-point profile noise and the contrast uncertainty (material prior or "
                     "calibrated fit); systematic terms are GSD 1.5 % and model form 3 %. Verified 95 % CI coverage of "
                     "the underlying model is 90.5 % on the synthetic benchmark."),
        }

    # recommended actions (+ ready-to-call tool hints)
    actions: List[str] = []
    calls: List[Dict[str, Any]] = []
    if blocked:
        actions.append("Do not report a width for this crack; tell the user the image cannot resolve it and present the re-shoot plan.")
        if camera or (gsd is not None and w_px is not None):
            actions.append("Re-shoot closer: the recommended standoff / shutter / speed per camera are in the re-shoot plan (metrology_plan_flight recomputes them).")
        call_args: Dict[str, Any] = {}
        if gsd is not None and w_px is not None:
            call_args = {"width_mm": round(max(w_px * gsd, 0.05), 3), "grade": "B"}
        elif distance is not None:
            call_args = {"width_mm": 0.3, "grade": "B"}
        if camera:
            call_args["camera"] = camera
        if call_args:
            calls.append({"tool": "metrology_plan_flight", "arguments": call_args,
                          "why": "plan a closer standoff so the crack spans >= 1 px (grade B) or >= 3 px (grade A)"})
    else:
        if grade == "B":
            actions.append("Grade B is contrast-dependent: calibrate the material contrast C with the printed gauge to shrink the CI "
                           "(from the ~26 % prior toward ~10 %).")
            calls.append({"tool": "metrology_generate_gauge", "arguments": {"widths_mm": [0.3, 0.5, 1.0, 2.0]},
                          "why": "print at 100 % scale, photograph on the surface, calibrate C, then pass calibration_path to metrology_measure_crack"})
            if w_mm is not None:
                a = {"width_mm": round(w_mm, 3), "grade": "A"}
                if camera:
                    a["camera"] = camera
                calls.append({"tool": "metrology_plan_flight", "arguments": a,
                              "why": "grade A (3 px, PSF FWHM <= 0.9 x width) gives a tighter, contrast-independent width"})
        if ci is not None and w_mm and ci / w_mm > 0.25:
            actions.append(f"The 95 % CI is wide (±{100 * ci / w_mm:.0f} % of the width): calibrate the contrast and/or fly closer for a grade A measurement.")
        cs_l = str(contrast_source or "").lower()
        contrast_is_calibrated = any(tok in cs_l for tok in ("calibrated", "calibration", "fixed"))
        if not contrast_is_calibrated and grade in ("A", "B"):
            if not any(c["tool"] == "metrology_generate_gauge" for c in calls):
                actions.append("The contrast came from the material prior; calibrate it with the gauge for a tighter interval.")
        actions.append("Report the width together with its 95 % CI, the grade and the material; use the report_sentence from the measurement as a template.")
        actions.append("Keep the run_id (audit log) so the measurement can be reproduced in the safety report.")
    if not actions:
        actions.append("Collect a measurement first (metrology_measure_crack) and then ask for the explanation again.")

    out["limitations"] = _static_limits()
    out["recommended_actions"] = actions
    out["suggested_tool_calls"] = calls
    out["do_not_claim"] = list(DO_NOT_CLAIM) + (list(BLOCKED_DO_NOT_CLAIM) if blocked else [])
    out["references"] = {
        "package": f"ortho-crack-metrology {ORTHO_VERSION}",
        "methodology": "ortho-crack-metrology/docs/METHODOLOGY.md (PSF budget, blur-invariant width, grades, uncertainty)",
        "benchmark": "synthetic 388-condition benchmark: median |error| naive 47.9 %, corrected 6.4 %, calibrated contrast 4.2 %; grade B/C naive 75.8 % / 254 % -> corrected 8.9 % / 7.5 %",
        "grade_thresholds_px": dict(GRADE_MIN_PIXELS),
    }
    if source:
        out["source"] = source
    return out


def explain_measurement_payload(measurement: Dict[str, Any], *, source: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Explain a full ``metrology_measure_crack`` payload (possibly several cracks)."""
    inputs = measurement.get("inputs") or {}
    gsd = _finite(inputs.get("gsd_mm"))
    sigma = _finite(inputs.get("sigma_px"))
    material = inputs.get("material")
    camera = inputs.get("camera")
    distance = _finite(inputs.get("distance_m"))
    cracks = measurement.get("cracks") or []
    if not cracks:
        return {
            "ok": True,
            "headline": "No crack was detected in this measurement — there is no width to explain.",
            "reportable": False, "blocked": False, "grade": None, "confidence": None,
            "evidence": {"n_cracks_found": 0, "gsd_mm": gsd, "sigma_px": sigma, "material": material, "camera": camera},
            "what_the_number_means": "metrology_measure_crack found no candidate that passed the line filter, skeleton and elongation checks.",
            "limitations": _static_limits(),
            "recommended_actions": [
                "Check that the crop really contains the crack and that it is in focus at the reported GSD.",
                "Lower min_length_px or raise max_cracks? No — first verify the GSD/sigma and material; then try a tighter crop around the crack.",
                "Do not state any crack width: no measurement exists for this image.",
            ],
            "suggested_tool_calls": [{"tool": "metrology_compute_gsd", "arguments": {"camera": camera or "dji_m4e_tele", "distance_m": distance or 5.0},
                                      "why": "verify the GSD / PSF at the shooting condition before re-capturing"}],
            "do_not_claim": ["Do not report a width when no crack was detected.",
                             "Do not assume 'no crack detected' means 'no crack exists' — it can be out of frame, out of focus or below the detection threshold."],
            "references": {"package": f"ortho-crack-metrology {ORTHO_VERSION}"},
            **({"source": source} if source else {}),
        }
    per: List[Dict[str, Any]] = []
    for c in cracks:
        info = {
            "grade": c.get("grade"), "reportable": c.get("reportable"), "flags": c.get("flags"),
            "width_mm": c.get("width_mm"), "ci95_mm": c.get("ci95_mm"), "rel_ci95": c.get("rel_ci95"),
            "width_px": c.get("width_px", c.get("observed_width_px")), "snr": c.get("snr"),
            "contrast": c.get("contrast"), "contrast_ci95": c.get("contrast_ci95"),
            "contrast_source": (c.get("contrast_source") or ("explicit contrast_fixed" if inputs.get("contrast_fixed") is not None
                                                                else inputs.get("contrast_source") or ("material prior" if inputs.get("material") else None))),
            "gsd_mm": c.get("gsd_mm", gsd), "sigma_px": c.get("sigma_px", sigma), "material": material,
            "camera": camera, "distance_m": distance,
        }
        ex = explain_crack(info, source=source)
        ex["index"] = c.get("index", len(per))
        per.append(ex)
    worst = max(per, key=lambda e: -GRADE_ORDER.get(str(e.get("grade") or "UNRESOLVABLE").upper(), 0))  # lowest grade
    top = dict(worst)
    top["cracks"] = per
    top["summary"] = {
        "n_cracks": len(per),
        "n_reportable": sum(1 for e in per if e.get("reportable")),
        "n_blocked": sum(1 for e in per if e.get("blocked")),
        "any_blocked": any(e.get("blocked") for e in per),
        "grades": [e.get("grade") for e in per],
        "flags": sorted({f for e in per for f in (e.get("flags") or [])}),
    }
    return top
