import sys
from pathlib import Path

from conftest import FakeJudge
from judge_core.types import Answer, Question


def test_prediction_cache_rejudges_only_changed_inputs(tmp_path, monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import toy_eval

    monkeypatch.setattr(toy_eval, "OUT", tmp_path)
    q = Question(key="q", kind="noul", instructions="?")
    judge = FakeJudge("j", {"q": Answer.noul(0.9)})
    data = [{"id": "a", "state": {"x": 1}}, {"id": "b", "state": {"x": 2}}]
    toy_eval.cached_preds("t", judge, data, q, workers=1)
    assert len(judge.requests) == 2
    toy_eval.cached_preds("t", judge, data, q, workers=1)
    assert len(judge.requests) == 2  # nothing changed: all cached
    data[1]["state"] = {"x": 3}
    data.append({"id": "c", "state": {"x": 4}})
    out = toy_eval.cached_preds("t", judge, data, q, workers=1)
    assert len(judge.requests) == 4 and [p.id for p in out] == ["a", "b", "c"]  # changed b + new c only
