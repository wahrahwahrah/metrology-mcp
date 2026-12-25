"""metrology-mcp: an MCP stdio server and CLI over ortho-crack-metrology.

Tools (all prefixed ``metrology_``):

* ``metrology_list_sensors``         — DJI Matrice 4E / Skydio X10 specs, official vs derived
* ``metrology_compute_gsd``          — GSD, PSF budget, Nyquist/grade limits at a flight condition
* ``metrology_plan_flight``          — max distance, recommended standoff, shutter and speed for a target width/grade
* ``metrology_measure_crack``        — measure crack width/length in an image (sandboxed path) with guardrail
* ``metrology_generate_gauge``       — printable crack-width calibration gauge (SVG)
* ``metrology_explain_uncertainty``  — structured audit summary an agent can explain to a human

Differentiators: a hallucination guardrail (no firm mm number for sub-Nyquist /
unresolvable cracks, automatic re-shoot plan) and a hash-chained ``audit.jsonl``
of every call for report reproducibility.
"""

__version__ = "0.1.0"
__author__ = "Seokjong Yoon"

SERVER_NAME = "metrology-mcp"
SERVER_TITLE = "Ortho Crack Metrology (MCP)"
