"""Fit the calibration behind `ops-judge triage --rerun-above` and write policies/ci_calibrators.json.

Maps the LLM's raw P(flaky_test) + P(infrastructure) to how often a rerun really fixed such a failure, using
every labeled case. Do not quote accuracy from this fit: it has seen all the answers. experiments.py measures
the same method on runs and repos it has not seen.

Usage:
  python scripts/fit_calibrator.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from eval_reruns import dedupe  # noqa: E402
from experiments import load  # noqa: E402
from judge_core.calibration import IsotonicCalibrator  # noqa: E402
from judge_core.judges.llm import DEFAULT_MODEL  # noqa: E402

rows = dedupe([json.loads(x) for x in (ROOT / "data/ci_eval.jsonl").read_text(encoding="utf-8").splitlines() if x])
pred = load("llm")
rows = [r for r in rows if r["id"] in pred]
cal = IsotonicCalibrator().fit([pred[r["id"]] for r in rows], [r["label"] == "flaky_test" for r in rows]).to_dict()
cal["y"] = [min(max(y, 0.05), 0.95) for y in cal["y"]]  # a handful of cases at the ends is no proof of 0% or 100%
out = {"model": os.environ.get("OPSJUDGE_LLM_MODEL", DEFAULT_MODEL), "cases": len(rows), "repos": len({r["repo"] for r in rows}),
       "calibrator": {k: [round(x, 4) for x in v] if isinstance(v, list) else v for k, v in cal.items()}}
(ROOT / "policies/ci_calibrators.json").write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
print(json.dumps(out))
