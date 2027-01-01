"""--rerun-above: act on the calibrated chance that a rerun fixes it when no single cause is certain."""

import argparse
from pathlib import Path

import pytest

from conftest import FakeJudge
from judge_core.calibration import IsotonicCalibrator
from judge_core.cascade import Cascade
from judge_core.judges.human import HumanQueue
from judge_core.judges.rule import RuleJudge
from judge_core.policy import OptionGroup, load_policies
from judge_core.store import Store
from judge_core.types import Answer
from ops_judge import triage
from ops_judge.ci.actions import Action, plan_action
from ops_judge.ci.executor import Context, comment_body

ROOT = Path(__file__).resolve().parents[1]
UNSURE = Answer.from_probs("choice", {"code_bug": .4, "flaky_test": .25, "infrastructure": .15, "environment": .1, "unknown": .1})
SURE_BUG = Answer.from_probs("choice", {"code_bug": .9, "flaky_test": .1, "infrastructure": 0, "environment": 0, "unknown": 0})
CAL = {("ci_failure_class:rerun_fixes_it", "llm"): IsotonicCalibrator([0.0, 0.4, 1.0], [0.0, 0.8, 1.0])}  # raw 0.40 -> 0.80


def run(answer, above=0.7, calibrators=CAL):
    p = load_policies(ROOT / "policies/ci.yaml")[0]
    if above:
        p.groups = {"rerun_fixes_it": OptionGroup(options=["flaky_test", "infrastructure"], accept_if_above=above)}
    store = Store()
    c = Cascade([p], {"rule": RuleJudge.from_policies([p]), "jev": FakeJudge("jev", fail=True),
                      "llm": FakeJudge("llm", {p.id: answer}), "human": HumanQueue(store)}, store, calibrators)
    return c.run({"error_excerpt": "x"})[p.id], store


def test_unsure_cause_but_likely_transient_is_rerun_and_not_queued():
    d, store = run(UNSURE)
    assert (d.status, d.decision, d.decided_by, d.basis) == ("decided", "flaky_test", "llm", "rerun_fixes_it")
    assert d.confidence == pytest.approx(0.8) and store.pending() == []
    assert plan_action(d, is_fork_pr=False, already_rerun=False).kind == "rerun"
    assert plan_action(d, is_fork_pr=True, already_rerun=False).kind == "comment_pr"
    note = comment_body(Context("o/r", 1, 1, "j", "u", 3, d.model_dump(), {}), Action("rerun", ""))
    assert "chance that a rerun fixes it: 80%" in note
    assert "flaky_test" not in note and "ause:" not in note  # code_bug scored higher here, so naming a cause would mislead
    assert "cause is unclear, but a rerun will probably fix this" in note and "not your code" not in note


@pytest.mark.parametrize("above,calibrators", [(0.9, CAL), (None, CAL), (0.1, {})])
def test_below_threshold_switched_off_or_uncalibrated_goes_to_a_person(above, calibrators):
    d, store = run(UNSURE, above, calibrators)
    assert d.status == "queued" and len(store.pending()) == 1


def test_a_confident_cause_still_wins():
    d, _ = run(SURE_BUG, above=0.01)
    assert (d.decision, d.basis) == ("code_bug", None)


def test_shipped_calibration_is_sane_and_tied_to_its_model(monkeypatch, capsys):
    monkeypatch.delenv("OPSJUDGE_LLM_MODEL", raising=False)
    cal = triage.rerun_calibrators()[("ci_failure_class:rerun_fixes_it", "llm")]
    ys = [cal(x / 100) for x in range(101)]
    assert ys == sorted(ys) and 0.05 <= ys[0] and ys[-1] <= 0.95
    monkeypatch.setenv("OPSJUDGE_LLM_MODEL", "another-model")
    assert triage.rerun_calibrators() == {} and "ignored" in capsys.readouterr().err


def test_default_leaves_the_gate_off(tmp_path):
    args = argparse.Namespace(rerun_above=None, jev=None, no_llm=True)
    c = triage.build_cascade(args, Store())
    assert c.calibrators == {} and c.policies["ci_failure_class"].groups == {}


def test_isotonic_fit_does_not_depend_on_the_order_of_equal_inputs():
    a = IsotonicCalibrator().fit([.5, .5, .5, .9], [0, 1, 1, 1])
    b = IsotonicCalibrator().fit([.5, .5, .5, .9], [1, 1, 0, 1])
    assert a(.5) == b(.5) == pytest.approx(2 / 3)
