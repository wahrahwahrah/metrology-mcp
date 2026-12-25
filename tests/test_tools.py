"""The six metrology tools through the server (validation, guardrail, audit, sandbox)."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from metrology_mcp.jsonrpc import dumps_strict
from metrology_mcp.security import SecurityError

from conftest import call, call_response


# --------------------------------------------------------------------------- list_sensors
def test_list_sensors_official_vs_derived(env):
    r = call(env, "metrology_list_sensors", {})
    assert r["ok"] is True and r["count"] == 6
    keys = [s["key"] for s in r["sensors"]]
    assert keys == ["dji_m4e_wide", "dji_m4e_medium_tele", "dji_m4e_tele", "skydio_x10_wide", "skydio_x10_narrow", "skydio_x10_tele"]
    dji = r["sensors"][0]
    assert set(dji["derived_fields"]) == {"sensor_width_mm", "sensor_height_mm", "focal_length_mm"}
    assert "sensor_width_mm" not in dji["official"] and "focal_length_mm" in dji["derived"]
    assert "resolution_px" in dji["official"] and dji["official"]["resolution_px"] == [5280, 3956]
    assert dji["derived"]["pixel_pitch_um"] == pytest.approx(3.2765, abs=0.01)
    assert "unit" not in dji["provenance"].lower() and "dji" in dji["provenance"].lower()
    skydio = next(s for s in r["sensors"] if s["key"] == "skydio_x10_wide")
    assert skydio["derived_fields"] == [] and "sensor_width_mm" in skydio["official"]
    assert skydio["official"]["sensor_width_mm"] == pytest.approx(13.1072)
    assert r["field_legend"]["official"].startswith("printed") and "NOT manufacturer-published" in r["field_legend"]["derived"]
    assert r["grade_thresholds_px"] == {"A": 3.0, "B": 1.0, "C": 0.5}
    assert r["audit"]["logged"] is True and len(r["audit"]["run_id"]) == 16


def test_list_sensors_platform_filter_and_errors(env):
    r = call(env, "metrology_list_sensors", {"platform": "skydio", "include_notes": False})
    assert r["count"] == 3 and all("Skydio" in s["official"]["platform"] for s in r["sensors"])
    assert all("notes" not in s for s in r["sensors"])
    resp = call_response(env, "metrology_list_sensors", {"platform": "parrot"})
    assert resp["isError"] is True and resp["structuredContent"]["error"]["code"] == "UNKNOWN_PLATFORM"


# --------------------------------------------------------------------------- compute_gsd
def test_compute_gsd_matches_package_model(env):
    r = call(env, "metrology_compute_gsd", {"camera": "dji_m4e_tele", "distance_m": 10.0})
    assert r["ok"] is True
    assert r["gsd"]["nadir_mm_per_px"] == pytest.approx(0.24792, abs=0.0005)
    assert r["psf"]["sigma_total_px"] > 0 and r["psf"]["fwhm_px"] == pytest.approx(2.35482 * r["psf"]["sigma_total_px"], abs=0.01)
    comps = r["psf"]["sigma_components_px"]
    total2 = sum(comps[k] ** 2 for k in ("diffraction", "lens", "pixel", "motion", "resample"))
    assert r["psf"]["sigma_total_px"] ** 2 == pytest.approx(total2, rel=1e-3)
    assert r["inputs"]["exposure_defaulted"] is True and r["inputs"]["exposure_text"] == "1/1000 s"
    assert r["nyquist"]["two_pixel_period_mm"] == pytest.approx(2 * r["gsd"]["nadir_mm_per_px"], rel=1e-3)
    assert r["nyquist"]["width_thresholds_mm"] == {"A": pytest.approx(3 * r["gsd"]["nadir_mm_per_px"], rel=1e-3),
                                                   "B": pytest.approx(r["gsd"]["nadir_mm_per_px"], rel=1e-3),
                                                   "C": pytest.approx(0.5 * r["gsd"]["nadir_mm_per_px"], rel=1e-3)}
    assert r["grade"] is None
    assert r["camera"]["key"] == "dji_m4e_tele" and "16" in r["camera"]["role"] or r["camera"]["role"] == "tele"
    assert "gsd_mm" in r["formulas"]


def test_compute_gsd_effects_of_speed_incidence_and_target_grade(env):
    base = call(env, "metrology_compute_gsd", {"camera": "dji_m4e_tele", "distance_m": 5.0, "speed_mps": 0.0})
    moving = call(env, "metrology_compute_gsd", {"camera": "dji_m4e_tele", "distance_m": 5.0, "speed_mps": 2.0, "exposure_s": 0.001})
    assert moving["psf"]["sigma_components_px"]["motion"] > 0
    assert moving["psf"]["sigma_total_px"] > base["psf"]["sigma_total_px"]
    oblique = call(env, "metrology_compute_gsd", {"camera": "dji_m4e_tele", "distance_m": 5.0, "incidence_deg": 40})
    assert oblique["gsd"]["along_tilt_mm_per_px"] > oblique["gsd"]["across_tilt_mm_per_px"] == oblique["gsd"]["nadir_mm_per_px"]
    # 0.3 mm at 5 m with the 168 mm-equivalent tele: 2.42 px -> grade B
    graded = call(env, "metrology_compute_gsd", {"camera": "dji_m4e_tele", "distance_m": 5.0, "target_width_mm": 0.3})
    assert graded["grade"]["grade"] == "B" and graded["grade"]["width_px"] == pytest.approx(2.42, abs=0.02)
    assert graded["grade"]["reportable_by_guardrail"] is True and graded["grade"]["sub_nyquist"] is False
    # a 0.05 mm target at 20 m is far below the measurement floor -> guardrail would block
    tiny = call(env, "metrology_compute_gsd", {"camera": "dji_m4e_wide", "distance_m": 20.0, "target_width_mm": 0.05})
    assert tiny["grade"]["grade"] in ("C", "UNRESOLVABLE")
    assert tiny["grade"]["reportable_by_guardrail"] is False and tiny["grade"]["below_measurement_floor"] is True
    assert "GUARDRAIL_WOULD_BLOCK" in env.audit.lookup(tiny["audit"]["run_id"])["flags"]


def test_compute_gsd_input_errors(env):
    from metrology_mcp.jsonrpc import JsonRpcError

    with pytest.raises(JsonRpcError) as ei:
        call(env, "metrology_compute_gsd", {"camera": "dji_m4e_tele", "distance_m": 0})
    assert ei.value.code == -32602
    resp = call_response(env, "metrology_compute_gsd", {"camera": "nope", "distance_m": 5})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "UNKNOWN_CAMERA"
    resp = call_response(env, "metrology_compute_gsd", {"camera": "dji_m4e_tele", "distance_m": 5, "aperture": 22})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "INPUT_OUT_OF_RANGE"
    resp = call_response(env, "metrology_compute_gsd", {"camera": "dji_m4e_wide", "distance_m": 5, "exposure_s": 0.0002})
    assert resp["isError"] and "minimum shutter" in resp["structuredContent"]["error"]["message"]
    with pytest.raises(JsonRpcError):
        call(env, "metrology_compute_gsd", {"camera": "dji_m4e_wide", "distance_m": 5, "resample": "lanczos"})
    with pytest.raises(JsonRpcError):
        call(env, "metrology_compute_gsd", {"camera": "dji_m4e_wide", "distance_m": 5, "incidence_deg": 88})
    # alias works
    r = call(env, "metrology_compute_gsd", {"camera": "m4e_tele", "distance_m": 5})
    assert r["camera"]["key"] == "dji_m4e_tele"


# --------------------------------------------------------------------------- plan_flight
def test_plan_flight_all_cameras_and_recommendation(env):
    r = call(env, "metrology_plan_flight", {"width_mm": 0.3, "grade": "B", "speed_mps": 1.0})
    assert r["ok"] and len(r["plans"]) == 6
    assert r["recommendation"] is not None
    rec = r["recommendation"]
    assert rec["recommended_distance_m"] > 0 and rec["required_shutter_text"].startswith("1/")
    assert "grade B" in rec["summary"] and rec["camera"] in {p["camera"] for p in r["plans"]}
    feasible = [p for p in r["plans"] if p["feasible"]]
    assert feasible and feasible[0]["recommended_distance_m"] >= feasible[-1]["recommended_distance_m"]
    top = feasible[0]
    assert top["camera"] == rec["camera"]
    for key in ("max_distance_geometry_m", "max_distance_optics_m", "max_distance_model_m", "recommended_gsd_mm",
                "recommended_width_px", "required_shutter_text", "max_speed_default_exposure_mps", "flags"):
        assert key in top
    # dji_m4e_tele for 0.3 mm grade B: geometry limit ~12.1 m at 1.0 m/s
    tele = next(p for p in r["plans"] if p["camera"] == "dji_m4e_tele")
    assert tele["max_distance_geometry_m"] == pytest.approx(12.1, abs=0.1)
    assert tele["recommended_distance_m"] == pytest.approx(0.85 * min(tele["max_distance_geometry_m"], tele["max_distance_optics_m"]), abs=0.05)


def test_plan_flight_single_camera_grade_c_and_impossible(env):
    one = call(env, "metrology_plan_flight", {"width_mm": 0.5, "grade": "B", "camera": "skydio_x10_tele"})
    assert len(one["plans"]) == 1 and one["plans"][0]["camera"] == "skydio_x10_tele"
    c = call(env, "metrology_plan_flight", {"width_mm": 0.3, "grade": "C"})
    assert c["recommendation"] is not None and c["plans"][0]["grade_at_recommended"] == "C"
    assert "detection only" in " ".join(c["notes"]).lower()
    # 0.05 mm at grade A is impossible for every module -> no recommendation + fallback block
    imp = call(env, "metrology_plan_flight", {"width_mm": 0.05, "grade": "A", "speed_mps": 1.0})
    assert imp["recommendation"] is None
    assert "fallback_for_lower_grades" in imp and "recommendation_hint" in imp
    assert all(p["feasible"] is False for p in imp["plans"])
    rec = env.audit.lookup(imp["audit"]["run_id"])
    assert "NO_FEASIBLE_CAMERA" in rec["flags"]
    # serialisable strict JSON: no NaN/Infinity leak
    dumps_strict(imp)


def test_plan_flight_input_errors(env):
    from metrology_mcp.jsonrpc import JsonRpcError

    with pytest.raises(JsonRpcError):
        call(env, "metrology_plan_flight", {"width_mm": 0.3, "grade": "Z"})
    with pytest.raises(JsonRpcError):
        call(env, "metrology_plan_flight", {})
    resp = call_response(env, "metrology_plan_flight", {"width_mm": 0.3, "camera": "dji_m4e_wide", "aperture": 22})
    assert resp["isError"] and "outside" in json.dumps(resp["structuredContent"]).lower()


# --------------------------------------------------------------------------- measure_crack
def test_measure_crack_reportable_grade_b(env, patch_images):
    r = call(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png", "gsd_mm": 0.3, "sigma_px": 0.85, "material": "concrete"})
    assert r["ok"] is True and r["n_cracks_found"] == 1
    c = r["cracks"][0]
    assert c["grade"] == "B" and c["reportable"] is True and c["blocked"] is False
    assert abs(c["width_mm"] - 0.6) < 0.2, c["width_mm"]
    assert c["ci_low_mm"] < c["width_mm"] < c["ci_high_mm"]
    assert c["ci95_mm"] == pytest.approx((c["ci_high_mm"] - c["ci_low_mm"]) / 2, abs=1e-3)
    assert c["width_mm_naive"] is not None and c["width_mm_naive"] != c["width_mm"]
    assert "report_sentence" in c and "grade B" in c["report_sentence"]
    assert c["contrast_source"] == "material prior" and c["length"]["corrected_mm"] > 0
    assert "points" not in c
    # image metadata + sha
    assert r["image"]["width"] == 160 and r["image"]["height"] == 160
    assert len(r["image"]["file_sha256"]) == 64 and r["image"]["size_bytes"] > 0
    # overlay written inside the output root
    assert r["overlay_png"] is not None and Path(r["overlay_png"]).exists()
    assert Path(r["overlay_png"]).resolve().is_relative_to(env.out.resolve())
    assert Path(r["overlay_png"]).name == "good_0p6mm_overlay.png"
    # guardrail block says nothing is blocked, but wide CI advisory may appear
    g = r["guardrail"]
    assert g["any_blocked"] is False and g["n_reportable"] == 1 and g["n_blocked"] == 0
    assert r["reshoot_plan"] is None
    assert r["inputs"]["gsd_source"] == "explicit gsd_mm" and r["inputs"]["sigma_source"] == "explicit sigma_px"
    # audit run id + summary stored for explain(run_id)
    rid = r["audit"]["run_id"]
    rec = env.audit.lookup(rid)
    assert rec["tool"] == "metrology_measure_crack"
    assert rec["inputs"][0]["role"] == "image" and rec["inputs"][0]["sha256"] == r["image"]["file_sha256"]
    assert rec["sensor"]["gsd_mm"] == 0.3 and rec["summary"]["cracks"][0]["width_mm"] == c["width_mm"]
    assert rec["summary"]["cracks"][0]["reportable"] is True
    # audit verify still holds after the call
    assert env.audit.verify()["ok"] is True


def test_measure_crack_subnyquist_is_blocked_without_any_mm_value(env):
    r = call(env, "metrology_measure_crack", {"image_path": "subnyquist.png", "gsd_mm": 0.3, "sigma_px": 1.6, "material": "steel"})
    assert r["ok"] is True and r["n_cracks_found"] == 1
    c = r["cracks"][0]
    assert c["reportable"] is False and c["blocked"] is True
    assert c["width_mm"] is None and c["width_mm_corrected"] is None and c["ci95_mm"] is None and c["width_mm_naive"] is None
    assert c["naive_withheld"] is True
    assert c["observed_width_px"] is not None and c["observed_width_px"] < 1.0
    assert "SUB_NYQUIST" in c["flags"] and "DETECTION_ONLY" in c["flags"]
    assert "GUARDRAIL" in c["message"]
    g = r["guardrail"]
    assert g["any_blocked"] is True and g["n_blocked"] == 1 and g["n_reportable"] == 0
    assert "SUB_NYQUIST" in g["flags"]
    plan = r["reshoot_plan"]
    assert plan is not None and plan["assumed_target_width_mm"] == pytest.approx(round(c["observed_width_px"] * 0.3, 3), abs=0.001)
    assert any(p["grade"] == "B" and p["feasible"] for p in plan["plans"])
    assert plan["recommendation"] and "m" in plan["recommendation"]
    # nothing in the serialised payload looks like a millimetre width claim
    raw = json.dumps(r["cracks"][0])
    assert '"width_mm": null' in raw and '"width_mm_naive": null' in raw
    # audit summary carries blocked state for explain(run_id)
    rec = env.audit.lookup(r["audit"]["run_id"])
    assert rec["summary"]["n_blocked"] == 1 and "SUB_NYQUIST" in rec["flags"]


def test_measure_crack_no_cracks_found(env):
    r = call(env, "metrology_measure_crack", {"image_path": "blank.png", "gsd_mm": 0.3, "sigma_px": 0.85})
    assert r["ok"] is True and r["n_cracks_found"] == 0 and r["cracks"] == []
    assert r["message"] and "No crack candidate" in r["message"]
    assert r["recommendations"] and any("Do not report" in x for x in r["recommendations"])
    assert r["overlay_png"] is None
    assert r["reshoot_plan"] is None and r["guardrail"]["any_blocked"] is False


def test_measure_crack_derives_gsd_and_sigma_from_camera(env):
    r = call(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png", "camera": "dji_m4e_tele", "distance_m": 12.1, "speed_mps": 0.0})
    assert r["ok"] is True
    assert r["inputs"]["camera"] == "dji_m4e_tele" and r["inputs"]["distance_m"] == 12.1
    assert r["inputs"]["gsd_mm"] == pytest.approx(0.3, abs=0.002)
    assert "camera model" in r["inputs"]["gsd_source"] and "camera model" in r["inputs"]["sigma_source"]
    assert r["inputs"]["sigma_px"] == pytest.approx(0.93, abs=0.02)
    assert r["n_cracks_found"] == 1 and r["cracks"][0]["reportable"] is True
    # gsd only + camera -> implied distance PSF
    r2 = call(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png", "camera": "dji_m4e_tele", "gsd_mm": 0.3})
    assert r2["ok"] is True and "implied" in r2["inputs"]["sigma_source"]
    assert any("implied distance" in w for w in r2["warnings"])


def test_measure_crack_calibration_store(env):
    from ortho_crack_metrology.calibration import CalibrationRecord, CalibrationStore

    rec = CalibrationRecord(camera="dji_m4e_tele", material="concrete", distance_m=12.1, gsd_mm=0.3, sigma_gauss_px=0.8,
                            sigma_total_px=0.9, contrast=0.8, contrast_sd=0.04, resample="bilinear",
                            target_width_mm=0.6, n_samples=50, rms_residual=0.01, method="line_profile", notes="unit test")
    store = CalibrationStore(env.data / "calibration.json")
    store.add(rec)
    store.save()
    r = call(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png", "gsd_mm": 0.3, "calibration_path": "calibration.json"})
    assert r["ok"] is True
    assert r["inputs"]["sigma_source"] == "calibration store" and r["inputs"]["sigma_px"] == pytest.approx(0.9)
    assert r["inputs"]["contrast_source"] == "calibration store"
    assert r["inputs"]["calibration_record"]["contrast"] == pytest.approx(0.8)
    assert r["n_cracks_found"] == 1 and r["cracks"][0]["contrast_source"] == "calibration store"
    # calibration file without a matching record -> warning, falls back to explicit sigma
    r2 = call(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png", "gsd_mm": 0.3, "sigma_px": 0.85,
                                                "calibration_path": "calibration.json", "material": "steel"})
    assert r2["ok"] is True and any("no record" in w for w in r2["warnings"])
    # invalid calibration file
    (env.data / "bad_cal.json").write_text("{not json", encoding="utf-8")
    resp = call_response(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png", "gsd_mm": 0.3, "sigma_px": 0.85,
                                                          "calibration_path": "bad_cal.json"})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] in ("CALIBRATION_INVALID",)


def test_measure_crack_outputs_and_options(env):
    r = call(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png", "gsd_mm": 0.3, "sigma_px": 0.85,
                                               "overlay_path": "custom/ov.png", "report_json_path": "reports/out.json",
                                               "include_points": True})
    assert r["ok"] is True
    assert Path(r["overlay_png"]).name == "ov.png" and Path(r["overlay_png"]).exists()
    assert Path(r["report_json"]).exists() and json.loads(Path(r["report_json"]).read_text(encoding="utf-8"))["ok"] is True
    assert "points" in r["cracks"][0] and len(r["cracks"][0]["points"]) > 10
    # overlay in the data root (not an output root) is refused
    resp = call_response(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png", "gsd_mm": 0.3, "sigma_px": 0.85,
                                                          "overlay_path": str(env.data / "evil.png")})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "PATH_NOT_ALLOWED"
    # save_overlay false
    r2 = call(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png", "gsd_mm": 0.3, "sigma_px": 0.85, "save_overlay": False})
    assert r2["overlay_png"] is None


def test_measure_crack_input_errors_and_sandbox(env, patch_images):
    from metrology_mcp.jsonrpc import JsonRpcError

    # missing GSD / sigma -> actionable tool errors
    resp = call_response(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png"})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "INPUT_REQUIRED"
    assert "gsd_mm" in resp["structuredContent"]["error"]["hint"]
    resp = call_response(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png", "gsd_mm": 0.3})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "INPUT_REQUIRED"
    assert "sigma_px" in resp["structuredContent"]["error"]["hint"]
    # path sandbox
    resp = call_response(env, "metrology_measure_crack", {"image_path": "/etc/passwd"})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "PATH_NOT_ALLOWED"
    resp = call_response(env, "metrology_measure_crack", {"image_path": "../outside.png"})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "PATH_NOT_ALLOWED"
    resp = call_response(env, "metrology_measure_crack", {"image_path": "missing.png"})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "FILE_NOT_FOUND"
    resp = call_response(env, "metrology_measure_crack", {"image_path": "notes.txt"})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "UNSUPPORTED_EXTENSION"
    resp = call_response(env, "metrology_measure_crack", {"image_path": "empty.png"})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] in ("EMPTY_FILE", "UNSUPPORTED_EXTENSION")
    # symlink pointing outside the root
    link = env.data / "link.png"
    link.symlink_to(patch_images["good"])
    resp = call_response(env, "metrology_measure_crack", {"image_path": "link.png", "gsd_mm": 0.3})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "SYMLINK_NOT_ALLOWED"
    # schema-level validation
    with pytest.raises(JsonRpcError):
        call(env, "metrology_measure_crack", {})
    with pytest.raises(JsonRpcError):
        call(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png", "gsd_mm": -1})
    with pytest.raises(JsonRpcError):
        call(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png", "max_cracks": 99})
    # failed calls are still audited as errors
    recs = env.audit.read_records(strict=True)
    errs = [r for r in recs if r["is_error"]]
    assert errs and errs[-1]["error"]["code"] in ("PATH_NOT_ALLOWED", "SYMLINK_NOT_ALLOWED", "FILE_NOT_FOUND", "UNSUPPORTED_EXTENSION")
    assert env.audit.verify()["ok"] is True


# --------------------------------------------------------------------------- generate_gauge
def test_generate_gauge_defaults_and_custom(env):
    r = call(env, "metrology_generate_gauge", {})
    assert r["ok"] is True
    p = Path(r["output_path"])
    assert p.exists() and p.suffix == ".svg" and p.resolve().is_relative_to(env.out.resolve())
    text = p.read_text(encoding="utf-8")
    assert text.startswith("<svg") and 'stroke-width="0.5000"' in text and "scale bar: 50 mm" in text
    assert r["nominal_widths_mm"] == [0.2, 0.3, 0.5, 1.0, 2.0]
    assert r["pixels_per_line_at_dpi"]["0.5"] == pytest.approx(0.5 / 25.4 * 1200, abs=0.05)
    assert r["svg"] == text and len(r["svg_sha256"]) == 64
    assert any("100 %" in x for x in r["instructions"])
    r2 = call(env, "metrology_generate_gauge", {"widths_mm": [0.3, 1.0], "dpi": 600, "label": False, "inline": False,
                                                 "output_path": "gauges/g600.svg"})
    assert r2["nominal_widths_mm"] == [0.3, 1.0] and r2["svg"] is None and "inline=false" in r2["inline_omitted_reason"]
    assert Path(r2["output_path"]).name == "g600.svg" and Path(r2["output_path"]).exists()
    assert 'stroke-width="1.0000"' in Path(r2["output_path"]).read_text(encoding="utf-8")


def test_generate_gauge_input_errors(env):
    from metrology_mcp.jsonrpc import JsonRpcError

    with pytest.raises(JsonRpcError):
        call(env, "metrology_generate_gauge", {"widths_mm": [0.01]})
    with pytest.raises(JsonRpcError):
        call(env, "metrology_generate_gauge", {"widths_mm": [25.0]})
    resp = call_response(env, "metrology_generate_gauge", {"output_path": str(env.data / "x.svg")})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "PATH_NOT_ALLOWED"
    resp = call_response(env, "metrology_generate_gauge", {"output_path": "x.png"})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "UNSUPPORTED_EXTENSION"
    with pytest.raises(JsonRpcError):
        call(env, "metrology_generate_gauge", {"widths_mm": [0.5] * 13})
    with pytest.raises(JsonRpcError):
        call(env, "metrology_generate_gauge", {"widths_mm": []})
    with pytest.raises(JsonRpcError):
        call(env, "metrology_generate_gauge", {"dpi": 100})


# --------------------------------------------------------------------------- explain_uncertainty
def test_explain_uncertainty_via_run_id_and_payload(env):
    m = call(env, "metrology_measure_crack", {"image_path": "good_0p6mm.png", "gsd_mm": 0.3, "sigma_px": 0.85})
    run_id = m["audit"]["run_id"]
    ex = call(env, "metrology_explain_uncertainty", {"run_id": run_id})
    assert ex["ok"] is True and ex["tool"] == "metrology_explain_uncertainty"
    assert ex["reportable"] is True and ex["grade"] == "B" and ex["confidence"] == "moderate"
    assert ex["source"]["type"] == "audit_log" and ex["source"]["run_id"] == run_id
    assert f"{m['cracks'][0]['width_mm']:.3f}" in ex["headline"]
    assert ex["uncertainty_budget"]["total_ci95_mm"] == pytest.approx(m["cracks"][0]["ci95_mm"], rel=0.05)
    assert ex["do_not_claim"] and ex["limitations"] and ex["recommended_actions"] and ex["suggested_tool_calls"]
    # same result from the measurement payload directly
    ex2 = call(env, "metrology_explain_uncertainty", {"measurement": m})
    assert ex2["reportable"] is True and ex2["source"]["type"] == "measurement_payload"
    assert ex2["headline"] == ex["headline"]
    # blocked measurement via run_id
    b = call(env, "metrology_measure_crack", {"image_path": "subnyquist.png", "gsd_mm": 0.3, "sigma_px": 1.6, "material": "steel"})
    exb = call(env, "metrology_explain_uncertainty", {"run_id": b["audit"]["run_id"]})
    assert exb["blocked"] is True and exb["reportable"] is False
    assert exb["headline"].startswith("No reportable width")
    assert any("Do not state ANY crack width" in d for d in exb["do_not_claim"])
    # no-crack measurement
    z = call(env, "metrology_measure_crack", {"image_path": "blank.png", "gsd_mm": 0.3, "sigma_px": 0.85})
    exz = call(env, "metrology_explain_uncertainty", {"run_id": z["audit"]["run_id"]})
    assert exz["evidence"]["n_cracks_found"] == 0 and "No crack was detected" in exz["headline"]


def test_explain_uncertainty_flat_fields_and_errors(env):
    ex = call(env, "metrology_explain_uncertainty", {"grade": "B", "width_mm": 0.5, "ci95_mm": 0.15, "width_px": 1.7,
                                                      "snr": 12.0, "contrast": 0.76, "gsd_mm": 0.3, "material": "concrete",
                                                      "camera": "dji_m4e_tele", "dji": "ignored-extra"})
    assert ex["ok"] is True and ex["reportable"] is True and ex["source"]["type"] == "flat_fields"
    assert "0.500 mm" in ex["headline"]
    blocked = call(env, "metrology_explain_uncertainty", {"grade": "C", "width_px": 0.7, "gsd_mm": 0.3, "camera": "dji_m4e_tele"})
    assert blocked["blocked"] is True and "No reportable width" in blocked["headline"]
    # errors
    resp = call_response(env, "metrology_explain_uncertainty", {"run_id": "ffffffffffffffff"})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "RUN_ID_NOT_FOUND"
    ls = call(env, "metrology_list_sensors", {})
    resp = call_response(env, "metrology_explain_uncertainty", {"run_id": ls["audit"]["run_id"]})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "RUN_ID_NOT_MEASUREMENT"
    from metrology_mcp.jsonrpc import JsonRpcError

    with pytest.raises(JsonRpcError) as ei:
        call(env, "metrology_explain_uncertainty", {})
    assert ei.value.code == -32602
    resp = call_response(env, "metrology_explain_uncertainty", {"measurement": {"no": "cracks"}})
    assert resp["isError"] and resp["structuredContent"]["error"]["code"] == "INPUT_TYPE"
