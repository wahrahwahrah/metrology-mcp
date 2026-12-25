"""Guardrail policy, blocked-crack shaping, re-shoot planner and explanation builder."""
from __future__ import annotations

import math

import pytest

from metrology_mcp.guardrail import (
    BLOCKED_DO_NOT_CLAIM, DO_NOT_CLAIM, GRADE_RULE_TEXT, NYQUIST_MIN_WIDTH_PX, assess_crack, build_reshoot_plan,
    explain_crack, explain_measurement_payload, shape_crack_payload,
)


def _crack(**kw):
    base = {"index": 0, "grade": "B", "width_px_corrected": 1.95, "width_mm_corrected": 0.585, "width_ci95_mm": 0.18,
            "width_rel_ci95": 0.307, "width_mm_naive": 0.618, "snr": 40.0, "contrast": 0.76, "contrast_ci95": 0.07,
            "n_points": 115, "psf_fwhm_px": 2.1, "gsd_mm": 0.3, "sigma_px": 0.85, "length_mm_corrected": 33.5,
            "length_mm_naive": 35.0, "length_px_corrected": 111.7}
    base.update(kw)
    return base


def test_reportable_grade_b_at_threshold():
    g = assess_crack(_crack(width_px_corrected=1.0))
    assert g["reportable"] is True and g["blocked"] is False
    assert "SUB_NYQUIST" not in g["flags"]
    assert g["policy"].startswith("A width in mm is reportable only")


def test_sub_nyquist_is_blocked_even_for_grade_b():
    g = assess_crack(_crack(width_px_corrected=0.99))
    assert g["blocked"] is True and "SUB_NYQUIST" in g["flags"]
    assert g["observed_width_px"] == 0.99


def test_grade_c_is_detection_only_blocked():
    g = assess_crack(_crack(grade="C", width_px_corrected=0.81))
    assert g["blocked"] is True and "SUB_NYQUIST" in g["flags"] and "DETECTION_ONLY" in g["flags"]
    # grade C from low SNR with a wide crack is still blocked (DETECTION_ONLY only)
    g2 = assess_crack(_crack(grade="C", width_px_corrected=1.4, snr=3.0))
    assert g2["blocked"] is True and g2["flags"] == ["DETECTION_ONLY"]


def test_unresolvable_is_blocked():
    for c in (_crack(grade="UNRESOLVABLE"), _crack(width_px_corrected=None), _crack(width_mm_corrected=None)):
        g = assess_crack(c)
        assert g["blocked"] is True and "UNRESOLVABLE" in g["flags"]


def test_advisory_flags():
    g = assess_crack(_crack(width_ci95_mm=0.18))
    assert "WIDE_CI" in g["flags"] and g["reportable"] is True  # 0.18/0.585 = 31 % > 25 %
    g2 = assess_crack(_crack(width_ci95_mm=0.05, snr=4.0))
    assert "MODERATE_SNR" in g2["flags"] and g2["reportable"] is True
    g3 = assess_crack(_crack(width_ci95_mm=0.05, snr=12.0))
    assert g3["flags"] == []


def test_shape_reportable_payload():
    c = _crack()
    out = shape_crack_payload(c, assess_crack(c))
    assert out["reportable"] is True and out["blocked"] is False
    assert out["width_mm"] == 0.585 and out["width_mm_corrected"] == 0.585
    assert out["ci95_mm"] == 0.18
    assert out["ci_low_mm"] == pytest.approx(0.405) and out["ci_high_mm"] == pytest.approx(0.765)
    assert out["grade_rule"] == GRADE_RULE_TEXT["B"]
    assert out["length"] == {"corrected_mm": 33.5, "corrected_px": 111.7, "naive_mm": 35.0}
    assert out["naive_minus_corrected_pct"] == pytest.approx(5.6, abs=0.1)
    assert "0.585 mm" in out["report_sentence"] and "95% CI 0.405-0.765" in out["report_sentence"]
    assert "naive FWHM" in out["report_sentence"]


def test_shape_blocked_payload_withholds_every_mm_value():
    c = _crack(grade="C", width_px_corrected=0.81)
    out = shape_crack_payload(c, assess_crack(c))
    assert out["reportable"] is False and out["blocked"] is True
    for key in ("width_mm", "width_mm_corrected", "ci95_mm", "ci_low_mm", "ci_high_mm", "width_mm_naive"):
        assert out[key] is None, key
        assert key in out  # the key exists and is explicitly null
    assert out["naive_withheld"] is True
    assert out["observed_width_px"] == 0.81
    assert set(out["blocked_reasons"]) == {"SUB_NYQUIST", "DETECTION_ONLY"}
    assert "GUARDRAIL" in out["message"] and "0.81 px" in out["message"]
    assert "length_detected_mm" in out and "do not quote" in out["length_note"]
    # no mm width leaks anywhere: every width / CI key is None (pixel observation is allowed)
    for k, v in out.items():
        if k == "observed_width_px":
            continue
        if "width" in k or k in ("ci95_mm", "ci_low_mm", "ci_high_mm"):
            assert v is None, (k, v)


def test_reshoot_plan_geometry_and_feasibility():
    plan = build_reshoot_plan(0.81, 0.3, camera="dji_m4e_tele", distance_m=5.0, speed_mps=1.0)
    assert plan["assumed_target_width_mm"] == 0.243
    assert "NOT a measurement" in plan["assumed_width_note"]
    assert plan["closer_factor_for_1px"] == pytest.approx(1.23, abs=0.01)
    assert plan["closer_factor_for_2px"] == pytest.approx(2.47, abs=0.01)
    dh = plan["distance_hints"]
    assert dh["current_distance_m"] == 5.0
    assert dh["max_distance_for_1px_m"] == pytest.approx(5.0 * 0.81, abs=0.01)
    assert dh["max_distance_for_2px_m"] == pytest.approx(5.0 * 0.81 / 2, abs=0.01)
    grades = [r["grade"] for r in plan["plans"]]
    assert grades[0] == "B" and "A" in grades  # grade B rows first
    assert all(r["camera"] == "dji_m4e_tele" for r in plan["plans"])
    b = [r for r in plan["plans"] if r["grade"] == "B"][0]
    assert b["feasible"] is True and b["recommended_distance_m"] > 0 and b["recommended_width_px"] >= 1.0
    assert plan["recommendation"] and "dji_m4e_tele" in plan["recommendation"]
    assert "m" in plan["recommendation"]
    # all cameras when camera is omitted
    plan2 = build_reshoot_plan(0.5, 0.3)
    assert len({r["camera"] for r in plan2["plans"]}) == 6
    assert plan2["distance_hints"] == {}
    # unknown camera falls back to all modules
    plan3 = build_reshoot_plan(0.5, 0.3, camera="nope")
    assert len({r["camera"] for r in plan3["plans"]}) == 6


def test_reshoot_plan_for_very_small_feature_needs_grade_b_feasible():
    plan = build_reshoot_plan(0.6, 0.3, camera="skydio_x10_tele", speed_mps=0.5)
    feasible_b = [r for r in plan["plans"] if r["grade"] == "B" and r["feasible"]]
    assert feasible_b, plan["plans"]
    assert feasible_b[0]["recommended_width_px"] >= 1.0


def test_explain_reportable_crack():
    info = {"grade": "B", "reportable": True, "flags": ["WIDE_CI"], "width_mm": 0.585, "ci95_mm": 0.18,
            "rel_ci95": 0.307, "width_px": 1.95, "snr": 40.0, "contrast": 0.76, "contrast_ci95": 0.07,
            "contrast_source": "material prior", "gsd_mm": 0.3, "sigma_px": 0.85, "material": "concrete",
            "camera": "dji_m4e_tele", "distance_m": 5.0}
    ex = explain_crack(info, source={"type": "test"})
    assert ex["grade"] == "B" and ex["confidence"] == "moderate" and ex["reportable"] is True
    assert "0.585 mm" in ex["headline"] and "95% CI 0.405-0.765" in ex["headline"]
    assert "blur-invariant" in ex["what_the_number_means"] and "FWHM" in ex["what_the_number_means"]
    budget = ex["uncertainty_budget"]
    assert budget["total_ci95_mm"] == pytest.approx(0.18, abs=1e-3)
    assert budget["components_pct_of_width"]["gsd_1.5pct"] == 1.5 and budget["components_pct_of_width"]["model_form_3pct"] == 3.0
    comps = budget["components_mm"]
    assert math.isclose(math.sqrt(comps["stat_profile_and_contrast"] ** 2 + comps["gsd_1.5pct"] ** 2 + comps["model_form_3pct"] ** 2), budget["total_ci95_mm"], rel_tol=1e-3)
    assert ex["evidence"]["width_mm"] == 0.585 and ex["evidence"]["camera"] == "dji_m4e_tele"
    assert ex["limitations"] and any("Synthetic" in l for l in ex["limitations"])
    assert any("calibrate" in a.lower() for a in ex["recommended_actions"])
    tools_suggested = [c["tool"] for c in ex["suggested_tool_calls"]]
    assert "metrology_generate_gauge" in tools_suggested and "metrology_plan_flight" in tools_suggested
    for d in DO_NOT_CLAIM:
        assert d in ex["do_not_claim"]
    assert not any(d in ex["do_not_claim"] for d in BLOCKED_DO_NOT_CLAIM)
    assert ex["references"]["package"].startswith("ortho-crack-metrology")


def test_explain_blocked_crack_carries_reshoot_advice_and_blocked_do_not_claim():
    info = {"grade": "C", "reportable": False, "flags": ["SUB_NYQUIST", "DETECTION_ONLY"], "width_mm": None,
            "ci95_mm": None, "width_px": 0.81, "snr": 7.0, "gsd_mm": 0.3, "sigma_px": 1.6, "material": "steel",
            "camera": None}
    ex = explain_crack(info)
    assert ex["blocked"] is True and ex["reportable"] is False and ex["confidence"] == "low (detection only)"
    assert ex["headline"].startswith("No reportable width") and "1.0 px" in ex["headline"]
    assert "uncertainty_budget" not in ex
    for d in BLOCKED_DO_NOT_CLAIM:
        assert d in ex["do_not_claim"]
    for d in DO_NOT_CLAIM:
        assert d in ex["do_not_claim"]
    calls = ex["suggested_tool_calls"]
    assert calls and calls[0]["tool"] == "metrology_plan_flight"
    assert calls[0]["arguments"]["grade"] == "B" and calls[0]["arguments"]["width_mm"] == pytest.approx(0.243)
    assert any("re-shoot" in a.lower() for a in ex["recommended_actions"])


def test_explain_unresolvable_and_flat_grade():
    ex = explain_crack({"grade": "UNRESOLVABLE", "reportable": False, "flags": ["UNRESOLVABLE"]})
    assert ex["confidence"] == "none" and "detection limits" in ex["headline"]
    # grade A without numbers -> reportable True but incomplete note
    ex2 = explain_crack({"grade": "A", "reportable": True, "width_mm": 1.1, "ci95_mm": 0.09, "width_px": 3.67,
                         "contrast_source": "calibration store"})
    assert ex2["confidence"] == "high" and ex2["reportable"] is True
    assert ex2["uncertainty_budget"]["total_ci95_mm"] == pytest.approx(0.09, abs=1e-3)
    # calibrated contrast: no gauge recommendation needed when no grade B action triggers it
    assert not any("contrast came from the material prior" in a for a in ex2["recommended_actions"])


def test_explain_measurement_payload_multiple_and_empty():
    payload = {
        "inputs": {"gsd_mm": 0.3, "sigma_px": 0.85, "material": "concrete", "camera": "dji_m4e_tele", "distance_m": 5.0},
        "cracks": [
            {"index": 0, "grade": "B", "reportable": True, "blocked": False, "flags": [], "width_mm": 0.585,
             "ci95_mm": 0.18, "width_px": 1.95, "snr": 40.0, "contrast": 0.76, "contrast_ci95": 0.07,
             "contrast_source": "material prior"},
            {"index": 1, "grade": "C", "reportable": False, "blocked": True, "flags": ["SUB_NYQUIST", "DETECTION_ONLY"],
             "width_mm": None, "ci95_mm": None, "width_px": 0.6, "snr": 3.0, "contrast": 0.7, "contrast_ci95": 0.07,
             "contrast_source": "material prior"},
        ],
    }
    ex = explain_measurement_payload(payload, source={"type": "measurement_payload"})
    assert ex["summary"] == {"n_cracks": 2, "n_reportable": 1, "n_blocked": 1, "any_blocked": True,
                             "grades": ["B", "C"], "flags": ["DETECTION_ONLY", "SUB_NYQUIST"]}
    assert len(ex["cracks"]) == 2 and ex["cracks"][0]["reportable"] is True and ex["cracks"][1]["blocked"] is True
    # the top-level verdict is the worst (blocked) crack
    assert ex["grade"] == "C" and ex["blocked"] is True
    assert ex["source"] == {"type": "measurement_payload"}
    # empty measurement
    ex0 = explain_measurement_payload({"inputs": {"gsd_mm": 0.3}, "cracks": []})
    assert ex0["reportable"] is False and ex0["evidence"]["n_cracks_found"] == 0
    assert any("Do not report a width" in d for d in ex0["do_not_claim"])
