# metrology-mcp

**A real MCP stdio server (JSON-RPC 2.0) + CLI that lets AI agents compute crack metrology instead of guessing it.** It wraps [`ortho-crack-metrology`](https://github.com/wahrahwahrah/ortho-crack-metrology) and exposes six `metrology_*` tools to Claude Desktop / Claude Code / Cursor / Grok so an agent can look up drone camera specs, compute GSD and the PSF budget, plan an inspection flight, **measure a crack width with a 95 % confidence interval and a grade**, print a calibration gauge and explain the uncertainty — without inventing numbers.

What makes it different from a thin wrapper:

* **Hallucination guardrail** — a crack thinner than 1 px (grade C, sub-Nyquist, UNRESOLVABLE) gets **no mm value at all** (`width_mm*` fields are `null`, even the naive FWHM width is withheld) plus a `blocked` flag, a warning message and an automatic **re-shoot plan** (recommended standoff / shutter / speed per camera module computed from the *assumed* width `observed_px × GSD`, clearly labelled as an assumption, not a measurement). `metrology_explain_uncertainty` adds an explicit `do_not_claim` list.
* **Hash-chained audit log (`audit.jsonl`)** — every tool call (arguments, input file SHA-256, sensor inputs, result digest, summary, warnings, flags) is appended with `prev_hash → record_hash`; `metrology-mcp audit verify` re-walks the chain. Each result returns `audit.run_id`, which `metrology_explain_uncertainty(run_id=…)` can look up again. Safety reports stay reproducible.
* **Sandboxed file access** — images must live below `--allow-root`; `..` traversal, absolute paths outside the roots, sibling-prefix tricks, **any symlink component**, wrong extensions, empty files and files over 80 MB / 60 MP are rejected with structured errors (`PATH_NOT_ALLOWED`, `SYMLINK_NOT_ALLOWED`, …). Generated overlays/gauges/reports are confined to `--output-root`.
* **Strict JSON everywhere** — `NaN` / `±Infinity` (planner results for impossible targets) are turned into `null` and never emitted; incoming `NaN` literals are rejected as parse errors; every response is validated before sending.
* **Agent-ready explanations** — `metrology_explain_uncertainty` returns evidence, an uncertainty budget in mm and % of the width, limitations, recommended next actions and **ready-to-call `suggested_tool_calls`** (generate a gauge, plan a grade-A flight).
* **Official vs derived specs** — `metrology_list_sensors` separates manufacturer-published fields from values derived from FOV/pixel count (DJI does not publish M4E sensor mm / focal mm / pixel pitch), with provenance strings.
* **Robust protocol handling** — NDJSON and `Content-Length` framing, batches, notifications, protocol-version negotiation, size caps, JSON-RPC error codes (-32700/-32600/-32601/-32602/-32603); malformed input never kills the server loop.

```
initialize ─► tools/list ─► metrology_list_sensors ─► metrology_compute_gsd / metrology_plan_flight
                                   │
                                   ├─► metrology_generate_gauge (print → photograph → calibrate contrast C)
                                   │
                                   ▼
                        metrology_measure_crack  ──► width_mm (95 % CI) + grade + overlay PNG   [reportable]
                                   │            └─► blocked: width_mm = null + re-shoot plan      [guardrail]
                                   ▼
                  metrology_explain_uncertainty(run_id)  ──► evidence · budget · limits · do_not_claim
                                   │
                                   ▼
                         audit.jsonl  (sha256 hash chain, run_id)
```

Dependencies: Python ≥ 3.10, `ortho-crack-metrology` (local sibling repo or its GitHub), `numpy`, `Pillow`.

---

## Install

```bash
# 1) the metrology engine (not on PyPI yet)
pip install git+https://github.com/wahrahwahrah/ortho-crack-metrology.git
#    or from a checkout:  pip install -e ../ortho-crack-metrology

# 2) this server
git clone https://github.com/wahrahwahrah/metrology-mcp.git
cd metrology-mcp
pip install -e .
metrology-mcp --version        # metrology-mcp 0.1.0 (ortho-crack-metrology)
```

If `pip` installs scripts outside `PATH` (common with `--user`): `export PATH="$HOME/.local/bin:$PATH"`, or run `python -m metrology_mcp ...`.

Sanity check (takes ~3 s, runs in a temporary sandbox on procedurally rendered synthetic patches):

```bash
metrology-mcp selftest
# {"ok": true, "checks_total": 9, "checks_passed": 9, ...}
pytest                         # 86 tests
python examples/client_demo.py # full MCP handshake + workflow over stdio
```

### Connect an MCP client

`examples/mcp_config.json`:

```json
{
  "mcpServers": {
    "metrology": {
      "command": "metrology-mcp",
      "args": ["serve", "--allow-root", "/abs/path/to/survey/images",
               "--output-root", "/abs/path/to/survey/output",
               "--audit-log", "/abs/path/to/survey/audit.jsonl"]
    }
  }
}
```

* **Claude Desktop** — paste into `claude_desktop_config.json` (`~/Library/Application Support/Claude/` on macOS).
* **Claude Code** — `claude mcp add metrology -- metrology-mcp serve --allow-root /abs/path/images --output-root /abs/path/out --audit-log /abs/path/audit.jsonl`
* **Cursor / Grok / any MCP client** — same command/args, transport = stdio.

Defaults if omitted: `--allow-root` = current directory, `--output-root` = first allow root, `--audit-log` = `$METROLOGY_MCP_AUDIT_LOG` or `~/.metrology-mcp/audit.jsonl`. `--no-audit` disables logging (then `explain_uncertainty(run_id=…)` is unavailable).

---

## The six tools

| tool | read-only | what it does |
|---|---|---|
| `metrology_list_sensors` | ✔ | DJI Matrice 4E (wide, medium tele, tele) + Skydio X10 (wide, narrow, telephoto): **official** vs **derived** fields, provenance, grade thresholds |
| `metrology_compute_gsd` | ✔ | GSD (nadir / across / along tilt), PSF sigma budget (diffraction, lens, pixel, motion, resample), FWHM px/mm, effective GSD, Nyquist + grade thresholds, optional target grade |
| `metrology_plan_flight` | ✔ | For a target width + grade: max distance (geometry / optics / at speed), recommended standoff (85 % of hover limit, ≥ min focus), GSD & width px there, required shutter, max safe speed, flags, recommendation |
| `metrology_measure_crack` | writes overlay | Measure a crack in an image (sandboxed path): `width_mm` + 95 % CI, grade, naive FWHM comparison, length, SNR, contrast; guardrail + re-shoot plan; overlay PNG; audit `run_id` |
| `metrology_generate_gauge` | writes SVG | Print-at-100 % calibration gauge with known line widths, 50 mm scale bar, 10 mm check square; returns SVG inline |
| `metrology_explain_uncertainty` | ✔ | From `run_id`, a measurement payload, or flat fields: verdict/confidence, what the number means, uncertainty budget, limitations, recommended actions, `suggested_tool_calls`, `do_not_claim` |

Every tool result has the MCP shape `{"content": [{"type": "text", "text": <pretty JSON>}], "structuredContent": <same object>, "isError": bool}` plus an `audit` block (`run_id`, `seq`, `record_hash`, `ts`, `logged`).

### `metrology_list_sensors`

```json
{
  "key": "dji_m4e_tele",
  "official": {"name": "DJI Matrice 4E - Tele (168 mm eq.)", "platform": "DJI Matrice 4E", "role": "tele",
               "resolution_px": [8192, 6144], "equivalent_focal_mm": 168.0, "diagonal_fov_deg": 15.0,
               "aperture_fstop": 2.8, "aperture_range": [2.8, 2.8], "shutter_type": "electronic",
               "min_focus_m": 3.0, "min_shutter_s": 0.0001},
  "derived": {"sensor_width_mm": 8.53, "sensor_height_mm": 6.4, "focal_length_mm": 42.0,
              "pixel_pitch_um": 1.0413, "crop_factor": 4.0, "equivalent_focal_derived_mm": 168.0, ...},
  "derived_fields": ["sensor_width_mm", "sensor_height_mm", "focal_length_mm"],
  "provenance": "https://www.dji.com/matrice-4-series/specs (sensor width/height/focal length are not published; derived from the 15° diagonal FOV and the pixel count)"
}
```

Skydio X10 modules have `derived_fields: []` (sensor size, focal length and pixel size come from Skydio's published camera metadata table). `field_legend` states the rule: report `official` as manufacturer specs, label anything from `derived` as derived.

### `metrology_compute_gsd`

`{"camera": "dji_m4e_tele", "distance_m": 10, "speed_mps": 1.0, "exposure_s": 0.001, "target_width_mm": 0.3}` →

```json
{
  "gsd": {"nadir_mm_per_px": 0.24792, "across_tilt_mm_per_px": 0.24792, "along_tilt_mm_per_px": 0.24792},
  "psf": {"sigma_total_px": 1.4913,
          "sigma_components_px": {"diffraction": 0.6448, "lens": 0.45, "pixel": 0.2887, "motion": 1.1644, "resample": 0.4082, "pre_sample": 1.405},
          "fwhm_px": 3.5119, "fwhm_mm": 0.8707, "effective_gsd_mm": 0.8707},
  "nyquist": {"two_pixel_period_mm": 0.4958, "width_thresholds_mm": {"A": 0.7438, "B": 0.2479, "C": 0.124}},
  "grade": {"target_width_mm": 0.3, "width_px": 1.21, "grade": "B", "nominal_snr": 7.98, "resolved": false,
            "psf_fwhm_px": 3.512, "reportable_by_guardrail": true, "sub_nyquist": true, "below_measurement_floor": false}
}
```

`exposure_s` defaults to the camera's hover exposure (1/500 mechanical, 1/1000 electronic) and must be ≥ the module's shortest shutter; `aperture` must be inside the module's aperture range. `sigma_motion_px = speed·exposure·1000 / gsd / √12`; terms combine in quadrature (`2.35482·σ_total = FWHM`). `grade.rule`: A = w ≥ 3 px & FWHM ≤ 0.9 w & SNR ≥ 5; B = w ≥ 1 px & SNR ≥ 3.5; C = w ≥ 0.5 px; else UNRESOLVABLE.

### `metrology_plan_flight`

`{"width_mm": 0.3, "grade": "B", "camera": "dji_m4e_tele"}` →

```json
{
  "recommendation": {"camera": "dji_m4e_tele", "grade": "B", "recommended_distance_m": 10.286, "recommended_gsd_mm": 0.255,
                     "recommended_width_px": 1.18, "required_shutter_text": "1/500 s", "max_speed_default_exposure_mps": 2.87,
                     "summary": "Fly dji_m4e_tele at <= 10.286 m (0.255 mm/px, 1.18 px crack, shutter 1/500 s) for grade B at 0.3 mm."},
  "plans": [{"camera": "dji_m4e_tele", "grade": "B", "feasible": true, "recommended_distance_m": 10.286,
             "max_distance_geometry_m": 12.101, "max_distance_optics_m": 12.101, "max_distance_at_speed_m": 12.101,
             "recommended_shutter_text": "1/500 s", "max_speed_default_exposure_mps": 2.87, "max_speed_min_shutter_mps": 22.961,
             "min_focus_m": 3.0, "aperture": 2.8, "grade_at_recommended": "B", "flags": ["diffraction_notable"], ...}]
}
```

Omit `camera` to plan for all six modules (sorted feasible-first, largest standoff first). `feasible = true` means the requested grade is reached at the recommended distance without `not_achievable_optics` / `min_focus`. When nothing is feasible the payload has `recommendation: null`, `fallback_for_lower_grades` and a hint. Flags: `not_achievable_optics`, `min_focus`, `needs_fast_shutter`, `slow_down`, `motion_blur_limited`, `diffraction_notable`. Grade C plans are returned with a "detection only" note (the guardrail will withhold a width for grade C).

### `metrology_measure_crack`

Input (any subset that resolves GSD and PSF sigma):
`image_path` (required, sandboxed), `gsd_mm` | `camera` + `distance_m` (derived from the sensor model) | camera + `gsd_mm` (PSF at the implied distance) | GeoTIFF world file; `sigma_px` | camera model | `calibration_path`; `material` (`concrete` default, `steel`, `generic`), `ortho_rectified` (default true), `incidence_deg`, `tilt_axis_deg`, `speed_mps`, `exposure_s`, `aperture`, `resample_kernel` (bilinear default), `contrast_fixed`, `calibration_path`, `max_cracks` (3), `min_length_px` (24), `include_points`, `save_overlay` (true), `overlay_path`, `report_json_path`.

Reportable crack (synthetic 0.6 mm concrete crack at 0.3 mm/px = 2.0 px, `sigma_px` 0.85):

```json
{
  "index": 0, "grade": "B", "reportable": true, "blocked": false, "flags": ["WIDE_CI"],
  "width_mm": 0.585, "width_mm_corrected": 0.585, "ci95_mm": 0.1798, "ci_low_mm": 0.4052, "ci_high_mm": 0.7648,
  "rel_ci95": 0.307, "width_mm_naive": 0.618, "naive_minus_corrected_pct": 5.6,
  "width_px": 1.95, "snr": 40.41, "contrast": 0.76, "contrast_ci95": 0.196, "n_profile_points": 115,
  "psf_fwhm_px": 2.022, "gsd_mm": 0.3, "sigma_px": 0.85,
  "length": {"corrected_mm": 36.05, "corrected_px": 120.2, "naive_mm": 38.57},
  "report_sentence": "Measured crack width 0.585 mm (95% CI 0.405-0.765 mm, grade B). The naive FWHM threshold reads 0.618 mm (+5.6% vs corrected) and should not be quoted. Length 36.1 mm (sub-pixel centreline).",
  "contrast_source": "material prior"
}
```

Blocked crack (0.3 mm steel crack, heavy blur → grade C, 0.81 px):

```json
{
  "index": 0, "grade": "C", "reportable": false, "blocked": true,
  "blocked_reasons": ["SUB_NYQUIST", "DETECTION_ONLY"], "flags": ["SUB_NYQUIST", "DETECTION_ONLY"],
  "width_mm": null, "width_mm_corrected": null, "ci95_mm": null, "ci_low_mm": null, "ci_high_mm": null,
  "width_mm_naive": null, "naive_withheld": true,
  "observed_width_px": 0.813, "snr": 6.99, "psf_fwhm_px": 4.73, "gsd_mm": 0.3, "sigma_px": 1.6,
  "length_detected_mm": 33.8,
  "message": "GUARDRAIL: no firm crack width is reported for this crack (grade C; observed width 0.81 px; reasons: SUB_NYQUIST, DETECTION_ONLY). Do not convert the pixel width to mm and quote it; describe it as not resolvable in this image and attach the re-shoot plan."
}
```

…and the response carries `reshoot_plan`:

```json
{
  "assumed_target_width_mm": 0.244,
  "assumed_width_note": "assumed = observed pixel width x GSD, for planning only — NOT a measurement; do not report it as the crack width",
  "closer_factor_for_1px": 1.23, "closer_factor_for_2px": 2.47,
  "recommendation": "Re-shoot from <= 9.074 m with skydio_x10_tele (grade B at 1.18 px, GSD 0.2074 mm/px, shutter 1/1000 s).",
  "plans": [{"camera": "skydio_x10_tele", "grade": "B", "feasible": true, "recommended_distance_m": 9.074,
             "recommended_gsd_mm": 0.2074, "recommended_width_px": 1.18, "recommended_shutter_text": "1/1000 s", ...}]
}
```

Other response fields: `guardrail {policy, any_blocked, n_cracks, n_reportable, n_blocked, flags}`, `n_cracks_found`, `n_candidates`, `overlay_png` (2× annotated PNG at `<output_root>/metrology_out/<stem>_overlay.png`), `image {path, file_sha256, size_bytes, width, height}`, `inputs {gsd_mm, gsd_source, sigma_px, sigma_source, contrast_source, calibration_record, …}`, `config {psf_fwhm_px, measurement_ms}`, `detection`, `limits`, `next_step`, `audit {run_id, …}`. No crack detected → `ok: true`, `n_cracks_found: 0`, `message`, `recommendations` (and no overlay).

**Guardrail policy** — a width in mm is reportable only when the grade is **A or B and the corrected width is ≥ 1.0 px** (the grade-B measurement floor). Grade C is detection-only. Blocked cracks carry explicit `null` width/CI keys (plus `naive_withheld: true`), a `blocked` flag, `observed_width_px` (pixels only!), and the re-shoot plan. `metrology_measure_crack` never hides the block behind a plain number.

**Calibration** — run `metrology_generate_gauge`, print at 100 %, photograph on the surface, sample a normal profile CSV and calibrate with `ortho-crack-metrology calibrate … --store calibration.json`. Pass `calibration_path` to `metrology_measure_crack`: the newest record for the camera/material supplies the calibrated contrast C (± sd), the PSF sigma (when no explicit sigma or camera+distance is given) and the resample kernel (unless overridden). The record is echoed in `inputs.calibration_record`.

### `metrology_generate_gauge`

Defaults `widths_mm: [0.2, 0.3, 0.5, 1.0, 2.0]`, `dpi: 1200`, `margin_mm: 12`, `label: true`, `output_path: <output_root>/crack_gauge.svg`. Returns `output_path`, `bytes`, `svg_sha256`, `nominal_widths_mm`, `pixels_per_line_at_dpi` (`0.3 mm → 14.17 px` at 1200 dpi), `instructions` (print at 100 % — no fit-to-page — verify the 50 mm scale bar; photograph with the survey settings; sample a normal profile; `ortho-crack-metrology calibrate …`), and the SVG inline (≤ 64 KB; `inline: false` omits it). SVG geometry is in millimetres; the 50 mm scale bar and a 10 mm check square allow a print scale correction.

### `metrology_explain_uncertainty`

Input: `run_id` (from `metrology_measure_crack`'s `audit.run_id`, looked up in the audit log) **or** `measurement` (the full payload) **or** flat fields with at least `grade` (`width_mm`, `ci95_mm`, `width_px`, `snr`, `contrast`, `contrast_ci95`, `contrast_source`, `gsd_mm`, `sigma_px`, `material`, `camera`, `distance_m`, `flags`).

```json
{
  "grade": "B", "confidence": "moderate", "reportable": true, "blocked": false,
  "headline": "Grade B measurement: 0.585 mm (95% CI 0.405-0.765 mm, ±0.180 mm).",
  "what_the_number_means": "width_mm is the blur-invariant equivalent width: the integrated linear-light luminance deficit of the crack profile divided by the intrinsic contrast C (w = E / C) … width_mm_naive is the FWHM comparison value only.",
  "evidence": {"grade": "B", "reportable": true, "width_mm": 0.585, "ci95_mm": 0.1798, "width_px": 1.95, "snr": 40.41, "contrast": 0.76, "gsd_mm": 0.3, "sigma_px": 0.85, "material": "concrete", "flags": ["WIDE_CI"]},
  "uncertainty_budget": {"total_ci95_mm": 0.1798,
     "components_mm": {"stat_profile_and_contrast": 0.1787, "gsd_1.5pct": 0.0088, "model_form_3pct": 0.0175},
     "components_pct_of_width": {"stat_profile_and_contrast": 30.6, "gsd_1.5pct": 1.5, "model_form_3pct": 3.0}},
  "recommended_actions": ["Grade B is contrast-dependent: calibrate the material contrast C with the printed gauge …",
                          "The 95 % CI is wide (±31 % of the width): calibrate the contrast and/or fly closer for a grade A measurement.", …],
  "suggested_tool_calls": [{"tool": "metrology_generate_gauge", "arguments": {"widths_mm": [0.3, 0.5, 1.0, 2.0]}, "why": "…"},
                           {"tool": "metrology_plan_flight", "arguments": {"width_mm": 0.585, "grade": "A"}, "why": "…"}],
  "limitations": ["Synthetic forward-model validation …", "Sub-pixel widths (grade B) depend on the material contrast C …", …],
  "do_not_claim": ["Do not report a single width without its 95 % CI and its grade.",
                   "Do not present width_mm_corrected as exact …",
                   "Do not quote the naive FWHM width (width_mm_naive) as the crack width …",
                   "Do not infer structural safety, severity, repair need or code compliance from this measurement alone …"],
  "references": {"package": "ortho-crack-metrology 0.1.0", "methodology": "…/docs/METHODOLOGY.md",
                 "benchmark": "synthetic 388-condition benchmark: median |error| naive 47.9 %, corrected 6.4 %, calibrated contrast 4.2 % …"},
  "source": {"type": "audit_log", "run_id": "ac5ee4461474647c", "seq": 7, "ts": "2026-12-25T14:38:37.560Z", "tool": "metrology_measure_crack"}
}
```

* Blocked crack → `headline` starts with "No reportable width: …", no `uncertainty_budget`, and the `do_not_claim` list gains the *blocked* items ("Do not state ANY crack width in mm for this crack…", "Do not convert the observed pixel width to mm and present it as a measurement…", "Do not say 'the crack is about X mm'…"); `suggested_tool_calls` plans a closer grade-B flight.
* A measurement payload with several cracks returns per-crack explanations under `cracks[]`, a `summary {n_cracks, n_reportable, n_blocked, any_blocked, grades, flags}`, and the top-level verdict is the **worst** crack.
* No cracks found → explanatory payload with `n_cracks_found: 0` and "do not report a width" guidance.

---

## Guardrail

| condition | flags | width fields | extra |
|---|---|---|---|
| grade A or B and `width_px ≥ 1.0` | `WIDE_CI` if CI > 25 % of width, `MODERATE_SNR` if B with SNR < 5 | full numbers + CI + report sentence | — |
| `width_px < 1.0` | `SUB_NYQUIST` (+ `DETECTION_ONLY` if grade C) | **all null** (`naive_withheld: true`) | `observed_width_px`, message, re-shoot plan |
| grade C (even with width ≥ 1 px, e.g. SNR 2.5–3.5) | `DETECTION_ONLY` | **all null** | same |
| grade UNRESOLVABLE (or missing width) | `UNRESOLVABLE` | **all null** | same |

The constant `NYQUIST_MIN_WIDTH_PX = 1.0` and the policy string are echoed in every measurement (`guardrail.policy`) and in the server `instructions`, so the agent sees the rule it must obey.

---

## Audit log (`audit.jsonl`)

One JSON object per line:

```json
{"schema": 1, "seq": 7, "ts": "2026-12-25T14:38:37.560Z", "tool": "metrology_measure_crack",
 "arguments": {"image_path": "crack_0p6mm.png", "gsd_mm": 0.3, "sigma_px": 0.85, "material": "concrete"},
 "inputs": [{"role": "image", "path": "/…/crack_0p6mm.png", "sha256": "…", "size_bytes": 84321}],
 "sensor": {"camera": null, "gsd_mm": 0.3, "sigma_px": 0.85, "sigma_source": "explicit sigma_px", "material": "concrete", …},
 "result_digest": "sha256(canonical result payload)", "summary": {"n_cracks": 1, "n_reportable": 1, "n_blocked": 0, "cracks": [{…}]},
 "warnings": [], "flags": ["WIDE_CI"], "is_error": false, "error": null,
 "prev_hash": "<record_hash of seq 6, or 64 zeros for seq 1>",
 "run_id": "ac5ee4461474647c", "record_hash": "<sha256 of the record without run_id / record_hash>"}
```

* `record_hash = sha256(canonical JSON of the record sans run_id & record_hash)`, `run_id = record_hash[:16]`. Editing, deleting or reordering any line breaks the chain — `audit verify` reports `broken_at` and the reason.
* Failed calls (`is_error: true`, e.g. `PATH_NOT_ALLOWED`) are recorded too.
* Oversized fields (e.g. `measurement` passed to `explain_uncertainty` with profile points) are replaced by `{_truncated, bytes, sha256, preview}` so lines stay small.
* Commands: `metrology-mcp audit verify [--log PATH]` (exit 0 ok / 1 broken), `audit tail -n 10`, `audit show RUN_ID`.
* Disable with `--no-audit` (not recommended for safety reports).

---

## Sandbox & security

| control | behaviour |
|---|---|
| allowed roots | inputs resolved against `--allow-root` (first root = base for relative paths); anything outside → `PATH_NOT_ALLOWED` (includes `..` traversal, sibling prefixes and symlink-free absolute paths elsewhere) |
| symlinks | any symlink component between the root and the file, or the file itself → `SYMLINK_NOT_ALLOWED` (even if it points inside the root); resolved path re-checked against the root |
| file checks | extension whitelist (images: png/jpg/jpeg/tif/tiff/bmp/webp/tga; calibration: json; overlay: png/jpg; gauge: svg; report: json), empty file → `EMPTY_FILE`, > 80 MB → `FILE_TOO_LARGE`, > 60 MP image → `IMAGE_TOO_LARGE`, directory → `NOT_A_FILE`, missing → `FILE_NOT_FOUND`, NUL/long/non-string → `INVALID_PATH` |
| outputs | `--output-root` only (default: first allow root); parent dirs created inside the root; symlink target or component, non-directory component, or wrong extension rejected |
| input decode | Pillow opens the header only; decode failures → `IMAGE_DECODE_FAILED` |
| protocol | max NDJSON line 1 MB, max framed message 8 MB → `-32600` "message exceeds the maximum size"; `NaN`/`Infinity` literals → `-32700` |

All violations become structured tool errors (`isError: true`, `structuredContent.error {code, message, hint?}`) audited as error records; the server keeps running.

---

## Protocol summary

* Transport: stdio, newline-delimited JSON (also accepts `Content-Length` framing); responses only on stdout, diagnostics on stderr.
* Methods: `initialize` (negotiates `2025-06-18` / `2025-03-26` / `2024-11-05`, falls back to the latest), `notifications/initialized` + other notifications (no response), `ping`, `tools/list`, `tools/call`.
* `initialize` returns `capabilities.tools.listChanged: false`, `serverInfo {name: metrology-mcp, version, title}` and `instructions` that state the workflow and the guardrail rule.
* Errors: `-32700` parse error, `-32600` invalid request, `-32601` method not found, `-32602` invalid params (missing/typed/range-invalid argument, unknown tool), `-32603` internal error. Batches supported; empty batch → `-32600`.
* Argument validation is done against the JSON Schemas in `tools/list` (types, required, enum, min/max, arrays, `anyOf` required groups); unknown extra keys are ignored. Domain failures (unknown camera, out-of-range condition, unknown run_id, sandbox violations, …) are `isError` tool results, not JSON-RPC errors.

CLI commands (same validation, guardrail and audit as the server):

```
metrology-mcp [GLOBAL] serve [--verbose]
metrology-mcp [GLOBAL] call TOOL --args '{"camera":"dji_m4e_tele","distance_m":10}' | --args-file args.json
metrology-mcp list-tools
metrology-mcp selftest [--keep]
metrology-mcp audit verify|tail|show [--log PATH] [-n N] [RUN_ID]
```

Global options (before or after the command): `--allow-root DIR` (repeatable), `--output-root DIR` (repeatable), `--audit-log PATH`, `--no-audit`, `--max-input-mb N`. Exit codes: `0` ok, `1` tool error / audit broken, `2` usage or config error.

---

## Python API

```python
from metrology_mcp.security import SecurityPolicy
from metrology_mcp.audit import AuditLog
from metrology_mcp.tools import MetrologyTools
from metrology_mcp.server import build_server

policy = SecurityPolicy.from_args(["/data/survey"], ["/data/survey/out"])
audit = AuditLog("/data/survey/audit.jsonl")
server = build_server(MetrologyTools(policy, audit=audit), audit=audit)

resp = server.invoke_tool("metrology_compute_gsd", {"camera": "dji_m4e_tele", "distance_m": 10})
resp["structuredContent"]["gsd"]["nadir_mm_per_px"]          # 0.24792
server.serve_stdio()                                         # or handle(msg) / serve_stdio(stdin, stdout)
```

Modules: `jsonrpc` (framing, sanitize), `security` (sandbox), `audit` (hash chain), `guardrail` (policy, re-shoot plan, explanation builder), `schemas` (tool JSON Schemas + descriptions), `tools` (the six handlers), `server` (protocol + stdio loop), `cli`.

---

## Re-review & test coverage (`pytest`, 86 tests)

| file | tests | covers |
|---|---|---|
| `test_jsonrpc.py` | 9 | NaN/Inf → null sanitizer with recorded paths, numpy/Path conversion, strict dumps, NDJSON + Content-Length framing, parse errors, NaN literal rejection, oversized line/body, line boundary, write framing |
| `test_security.py` | 10 | relative/absolute inputs, traversal, outside absolute, sibling-prefix, symlinks (file, dir component, escape), missing/dir/empty/NUL/long/non-string, extension whitelist, size limit, output resolution + parent creation, output outside/symlink/extension/directory/file-as-parent, root validation |
| `test_audit.py` | 9 | append chain, genesis prev_hash, run_id prefix, result digest, reopen continuation, tamper detection (edit, delete, reorder, bad JSON), missing/empty log, lookup by run_id/hash/seq, disabled log, NaN-safe record, oversized field truncation |
| `test_guardrail.py` | 13 | threshold exactly 1.0 px reportable, sub-Nyquist blocked for grade B, grade C detection-only, UNRESOLVABLE, advisory flags, reportable/blocked payload shaping (no mm leak), re-shoot plan geometry/distance hints/feasibility/all cameras, explanation for reportable, blocked and UNRESOLVABLE cracks, multi-crack and empty measurements |
| `test_tools.py` | 19 | all six tools end-to-end on synthetic patches: list_sensors official/derived split + filter; compute_gsd model values, speed/incidence effects, target grade, guardrail flag, error paths, alias; plan_flight all cameras, recommendation, single camera, grade C, impossible target fallback, strict-JSON; measure_crack reportable grade B with CI + overlay + audit summary, sub-Nyquist blocked with null widths + re-shoot plan, no-crack image, camera-derived GSD/sigma, implied-distance PSF, calibration store apply/warn/invalid, overlay/report/points options, sandbox + schema errors with error auditing; generate_gauge SVG content/options/errors; explain_uncertainty via run_id, payload, flat fields, blocked, no-crack, error codes |
| `test_protocol_server.py` | 15 | initialize negotiation, capabilities, instructions, ping, tools/list shape + annotations + required + anyOf, notifications silent, invalid requests, batches, param validation, envelope + audit record, error results audited, audit-disabled server, strict JSON on impossible plan, stdio conversation (mixed valid/invalid/oversized), Content-Length over stdio, `tool_descriptions` |
| `test_cli.py` | 10 | list-tools, call (args/args-file), audit verify/show/tail, exit codes (bad JSON, tool error, security error, unknown tool, bad root), tamper detection, `--no-audit`, global options before subcommand, selftest (and `--keep`), `--version`, real subprocess stdio server round-trip (initialize → tools/list → 3 calls → explain by run_id → sandbox error keeps server alive → audit verify) |

Issues found and fixed while re-reviewing / testing (regressions kept as tests):

1. **`plan_flight` "feasible" wrongly rejected grade C plans** — the ≥ 1 px guardrail floor was applied to the requested-grade check, so every grade C plan (0.5–1 px by definition) came back `recommendation: null`; feasibility is now purely "requested grade reached at the recommended distance" (`grade_at_recommended ≥ grade`, no `not_achievable_optics`/`min_focus`).
2. **Fallback plans for impossible targets listed unachievable rows** — `fallback_for_lower_grades` accepted rows whose `grade_at_recommended` was `UNRESOLVABLE` or below the requested grade; now filtered by grade order and re-tested (`test_plan_flight_single_camera_grade_c_and_impossible`).
3. **`explain_uncertainty(run_id)` on an audit-disabled server returned `RUN_ID_NOT_FOUND`** instead of a clear `AUDIT_UNAVAILABLE`; now checks the log's enabled state (`test_server_without_audit_log`).
4. **Single-camera `plan_flight` silently returned a failed row** for an aperture outside the module's range or a shutter shorter than its minimum; with `camera` given these are now `INPUT_OUT_OF_RANGE` tool errors (multi-camera plans still report per-module error rows).
5. **Audit tail reader disabled the log on oversized records** — a record bigger than the 64 KB tail window (e.g. a huge `measurement` argument with profile points) made `_ensure_tail` fail and silently turned logging off; fixed by capping large fields (`_cap_field` → `{_truncated, bytes, sha256, preview}` at 32 KB), enlarging the tail window to 256 KB and falling back to a full scan before ever disabling.
6. **Output path with a file as an intermediate component crashed with a generic internal error** (`mkdir` `NotADirectoryError`); now `NOT_A_DIRECTORY`, and `mkdir` failures become `OUTPUT_ERROR`.
7. **NDJSON line boundary off-by-one** — a line of exactly `MAX_LINE_BYTES + 1` bytes ending in `\n` was accepted; the size check is now `len(line) > MAX_LINE_BYTES` regardless of the trailing newline.
8. **`contrast_source` was hard-coded to "calibrated / material prior" in explanations**, misreporting calibration-store and explicit `contrast_fixed` sources; per-crack `contrast_source` is now recorded by the measurement and carried through the audit summary.
9. **`sanitize`/`dumps` strictness** — outgoing payloads are always sanitised with `allow_nan=False` and incoming `NaN`/`Infinity` literals are rejected (parse error), so a `NaN` recommendation from the planner can never leak into JSON.

Earlier during development: calibration record attribute handling, `measure_crack` schema ranges duplicated handler checks (unreachable-by-server checks moved to schema assertions), `--args` non-object handling, `explain_uncertainty` unknown extra keys tolerated.

---

## Limitations

* Image metrology only — grades, distances and intervals are model predictions from `ortho-crack-metrology` (validated on its synthetic benchmark: median |error| naive 47.9 % → corrected 6.4 % → calibrated contrast 4.2 %); they are not a structural safety assessment.
* One crack profile per detected candidate; false positives (seams, form-tie lines, cables, shadows) are not modelled — mask them before measuring.
* The image path sandbox is lexical + symlink-component based (no TOCTOU lock); single-threaded stdio server (no concurrent calls).
* `explain_uncertainty(run_id)` reads the whole audit file on each lookup (fine for thousands of records); the audit log is append-only, not mirrored.
* No resource endpoints/prompts, no HTTP transport — stdio only (put it behind an MCP gateway if you need HTTP).
* Video clips, multispectral data and 3D models are out of scope.

## Repository layout

```
metrology_mcp/   jsonrpc · security · audit · guardrail · schemas · tools · server · cli
examples/        client_demo.py (stdio client walking the full workflow) · mcp_config.json
tests/           86 pytest tests
```

## License

MIT © Seokjong Yoon
