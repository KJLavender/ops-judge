"""All follow-up experiments on the rerun dataset, from cached predictions (no model calls here).

  1. per-model metrics, on all cases and on cases without label noise
  2. calibration: cross-validated isotonic fit -> ECE before/after; "answer only when sure" curve.
     Jobs of one run stay in one fold, and numbers are averaged over 20 random splits (one split can be lucky);
     "unseen_repo" fits on all other repos instead
  3. cost-based threshold: rerun vs send-to-human, minimising expected engineer minutes
  4. live policy: what `ops-judge triage` does with these cases, with and without --rerun-above
  5. agreement: decision model + LLM must agree, otherwise human
  per-repo breakdown

Writes data/experiments.json (read by build_site.py) and prints a readable summary.

Usage:
  python scripts/experiments.py [--models llm,kev,...] [--rerun-cost 1 --human-cost 15 --delay-cost 5]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from eval_reruns import TRANSIENT, auroc, dedupe  # noqa: E402
from judge_core import RuleJudge, load_policies  # noqa: E402
from judge_core.calibration import IsotonicCalibrator, ece  # noqa: E402
from judge_core.cascade import verdict  # noqa: E402
from judge_core.types import Answer, JudgeRequest  # noqa: E402

OUT = ROOT / "examples/out"
FOLDS, SPLITS = 5, 20


def p_transient(a: dict) -> float:
    if a["kind"] == "noul":  # split-question runs store P(transient) directly
        return float(a["value"])
    return sum(a["probabilities"].get(k, 0.0) for k in TRANSIENT)


def load_answers(name: str) -> dict[str, dict]:
    path = OUT / f"preds_reruns_{name}.jsonl"
    if not path.exists():
        return {}
    preds = map(json.loads, path.read_text(encoding="utf-8").splitlines())
    return {p["id"]: p["answer"] for p in preds if p.get("answer")}


def load(name: str) -> dict[str, float]:
    return {i: p_transient(a) for i, a in load_answers(name).items()}


def cv_calibrate(s: np.ndarray, y: np.ndarray, groups: np.ndarray, folds: int = FOLDS, seed: int = 0) -> np.ndarray:
    """Out-of-fold isotonic calibration: each case is calibrated by a fit that saw nothing of its group."""
    names = np.random.default_rng(seed).permutation(np.unique(groups))
    out = np.zeros(len(y))
    for fold in np.array_split(names, folds):
        test = np.isin(groups, fold)
        cal = IsotonicCalibrator().fit(s[~test], y[~test])
        out[test] = [cal(x) for x in s[test]]
    return out


def average(items: list):
    """Element-wise mean of equally shaped nested dicts / lists of numbers (None = not defined for that split)."""
    first = items[0]
    if isinstance(first, dict):
        return {k: average([x[k] for x in items]) for k in first}
    if isinstance(first, list):
        return [average([x[i] for x in items]) for i in range(len(first))]
    nums = [x for x in items if x is not None]
    return float(np.mean(nums)) if nums else None


def live_policy(rows: list[dict], answers: dict[str, Answer], cals: list[np.ndarray], y: np.ndarray, above: float | None) -> dict:
    """Rule tier, then the LLM with the thresholds in policies/ci.yaml, then optionally --rerun-above."""
    policy = load_policies(ROOT / "policies/ci.yaml")[0]
    rule, question = RuleJudge.from_policies([policy]), policy.to_question()
    decided = []
    for r in rows:
        hit = rule.judge(JudgeRequest(state=r["state"], questions=[question])).answers.get(policy.id)
        ok, value = (True, hit.value) if hit else verdict(policy, answers[r["id"]])
        decided.append(value if ok else None)
    transient, open_ = np.array([v in TRANSIENT for v in decided]), np.array([v is None for v in decided])

    def one(cal: np.ndarray) -> dict:
        rerun = transient | (open_ & (cal >= above)) if above is not None else transient
        human = open_ & ~rerun
        return {"rerun": int(rerun.sum()), "rerun_fixed_it": float(y[rerun].mean()),
                "to_human": int(human.sum()), "to_human_rerun_would_fix": int(y[human].sum())}

    return average([one(c) for c in cals])


def metrics(s: np.ndarray, y: np.ndarray) -> dict:
    return {"n": int(len(y)), "accuracy": float(np.mean((s >= 0.5) == y)), "auroc": auroc(s, y), "ece": ece(s, y, 5)}


def selective(s: np.ndarray, y: np.ndarray) -> list[dict]:
    """Answer only when max(p, 1-p) >= t: coverage vs accuracy on the answered part."""
    conf = np.maximum(s, 1 - s)
    rows = []
    for t in (0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95):
        m = conf >= t
        rows.append({"threshold": t, "answered": int(m.sum()), "coverage": float(m.mean()),
                     "accuracy": float(np.mean((s[m] >= 0.5) == y[m])) if m.any() else None,
                     "always_rerun": float(y[m].mean()) if m.any() else None})
    return rows


def cost_policy(s: np.ndarray, y: np.ndarray, c_rerun: float, c_human: float, c_delay: float) -> dict:
    """Two actions per failure: auto-rerun or send to a human.
    rerun:  c_rerun, and if the rerun does not help, a human still has to look (+ c_human + c_delay)
    human:  c_human (wasted when a rerun would have fixed it)
    Expected cost says: rerun iff P(transient) > (c_rerun + c_delay) / (c_human + c_delay)."""
    threshold = (c_rerun + c_delay) / (c_human + c_delay)

    def total(rerun: np.ndarray) -> float:
        return float(np.sum(np.where(rerun, c_rerun + (1 - y) * (c_human + c_delay), c_human)))

    return {
        "threshold": threshold,
        "always_human": total(np.zeros_like(y, bool)),
        "always_rerun": total(np.ones_like(y, bool)),
        "model": total(s > threshold),
        "oracle": total(y.astype(bool)),
        "reruns": int((s > threshold).sum()),
        "persistent_rerun": int(((s > threshold) & (y == 0)).sum()),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(ROOT / "data/ci_eval.jsonl"))
    ap.add_argument("--models", default="llm,llm-nocontext,llm-split,kev,kev-split")
    ap.add_argument("--rerun-cost", type=float, default=1.0, help="engineer-minutes equivalent of an automatic rerun")
    ap.add_argument("--human-cost", type=float, default=15.0, help="minutes for a human to investigate a failure")
    ap.add_argument("--delay-cost", type=float, default=5.0, help="extra minutes lost when a useless rerun delays the human")
    args = ap.parse_args()

    rows = dedupe([json.loads(x) for x in Path(args.data).read_text(encoding="utf-8").splitlines() if x])
    gold = {r["id"]: int(r["label"] == "flaky_test") for r in rows}
    clean = {r["id"] for r in rows if not r.get("label_noise")}
    repo = {r["id"]: r["repo"] for r in rows}
    report: dict = {"n": len(rows), "n_transient": sum(gold.values()), "n_clean": len(clean),
                    "repos": sorted(set(repo.values())), "models": {}}
    report["costs"] = {"rerun": args.rerun_cost, "human": args.human_cost, "delay": args.delay_cost}
    report["majority"] = {"all": max(np.mean(list(gold.values())), 1 - np.mean(list(gold.values()))),
                          "clean": max(np.mean([gold[i] for i in clean]), 1 - np.mean([gold[i] for i in clean]))}

    scores: dict[str, list[dict[str, float]]] = {}  # model -> one {case: calibrated score} per split
    for name in args.models.split(","):
        p = load(name)
        ids = [r["id"] for r in rows if r["id"] in p]
        if len(ids) < len(rows) * 0.9:
            continue  # missing or partial run: skip rather than report on a different subset
        s, y = np.array([p[i] for i in ids]), np.array([gold[i] for i in ids], float)
        runs = np.array(["#".join(i.split("#")[:2]) for i in ids])
        repos = np.array([repo[i] for i in ids])
        cals = [cv_calibrate(s, y, runs, seed=k) for k in range(SPLITS)]
        unseen = cv_calibrate(s, y, repos, folds=len(set(repos)))
        scores[name] = [dict(zip(ids, c)) for c in cals]
        m_clean = [k for k, i in enumerate(ids) if i in clean]
        by_repo = defaultdict(list)
        for k, i in enumerate(ids):
            by_repo[repo[i]].append(k)
        report["models"][name] = {
            "raw": metrics(s, y), "calibrated": average([metrics(c, y) for c in cals]),
            "unseen_repo": metrics(unseen, y),
            "clean": average([metrics(c[m_clean], y[m_clean]) for c in cals]),
            "selective": average([selective(c, y) for c in cals]),
            "cost": average([cost_policy(c, y, args.rerun_cost, args.human_cost, args.delay_cost) for c in cals]),
            "cost_sensitivity": {str(h): average([cost_policy(c, y, args.rerun_cost, h, args.delay_cost) for c in cals]) for h in (5, 15, 30, 60)},
            "by_repo": {r: {"n": len(ks), "majority": float(max(y[ks].mean(), 1 - y[ks].mean())),
                            "accuracy": float(np.mean([(c[ks] >= 0.5) == y[ks] for c in cals]))} for r, ks in sorted(by_repo.items())},
        }

        if name == "llm" and len(ids) == len(rows):
            answers = {i: Answer.model_validate(a) for i, a in load_answers(name).items()}
            report["live_policy"] = {
                "as_configured": live_policy(rows, answers, cals, y, None),
                **{f"rerun_above_{t}": live_policy(rows, answers, cals, y, t) for t in (0.7, 0.8, 0.9)},
                "rerun_above_0.7_unseen_repo": live_policy(rows, answers, [unseen], y, 0.7)}

    # 5. agreement: a decision model and the LLM both confident and on the same side -> decide; else human
    pairs = {}
    for dm in ("kev-split", "kev"):
        if dm in scores and "llm" in scores:
            ids = [i for i in scores["llm"][0] if i in scores[dm][0]]
            y = np.array([gold[i] for i in ids], float)
            for t in (0.5, 0.6, 0.7):
                per_split = []
                for sa, sb in zip(scores[dm], scores["llm"]):
                    a, b = np.array([sa[i] for i in ids]), np.array([sb[i] for i in ids])
                    agree = ((a >= t) & (b >= t)) | ((a <= 1 - t) & (b <= 1 - t))
                    per_split.append({"decided": int(agree.sum()), "coverage": float(agree.mean()),
                                      "accuracy": float(np.mean((b[agree] >= 0.5) == y[agree])) if agree.any() else None})
                pairs[f"{dm}+llm@{t}"] = average(per_split)
    report["agreement"] = pairs
    (ROOT / "data/experiments.json").write_text(json.dumps(report, indent=1), encoding="utf-8")

    print(f"cases {report['n']} (transient {report['n_transient']}), without label noise {report['n_clean']}; "
          f"majority {report['majority']['all']:.3f} / clean {report['majority']['clean']:.3f}")
    for name, m in report["models"].items():
        r, c, cl, cost = m["raw"], m["calibrated"], m["clean"], m["cost"]
        print(f"{name:13} acc {r['accuracy']:.3f}->{c['accuracy']:.3f}  auroc {r['auroc']:.3f}  "
              f"ece {r['ece']:.3f}->{c['ece']:.3f}  unseen repo acc {m['unseen_repo']['accuracy']:.3f}  clean acc {cl['accuracy']:.3f}  "
              f"cost {cost['model']:.0f} (human {cost['always_human']:.0f}, rerun {cost['always_rerun']:.0f}, oracle {cost['oracle']:.0f})")
    for k, v in report.get("live_policy", {}).items():
        print(f"live policy {k}: reruns {v['rerun']:.0f} ({v['rerun_fixed_it']:.1%} fixed), "
              f"to a person {v['to_human']:.0f} (a rerun would have fixed {v['to_human_rerun_would_fix']:.0f})")
    for k, v in pairs.items():
        print(f"agreement {k}: decides {v['decided']:.0f} ({v['coverage']:.0%}), accuracy {v['accuracy']}")


if __name__ == "__main__":
    main()
