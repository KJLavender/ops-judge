"""`ops-judge triage` over several failed jobs, with GitHub replaced by canned answers."""

import pytest

from ops_judge import triage as t
from ops_judge.ci import executor

RUN = {"id": 7, "html_url": "u", "run_attempt": 1, "conclusion": "failure", "created_at": "2026-01-02T00:00:00Z",
       "head_branch": "b", "head_sha": "s", "workflow_id": 1, "head_repository": {"full_name": "o/r"},
       "pull_requests": [{"number": 3, "base": {"repo": {"url": "https://api.github.com/repos/o/r"}}}]}
SPOT = "##[error]AWS interrupted the EC2 Spot instance\n"  # decided by a rule: infrastructure


@pytest.fixture
def github(monkeypatch, tmp_path):
    state = {"jobs": [], "logs": {}, "cmds": []}

    def gh(path, raw=False):
        if path.endswith("/logs"):
            log = state["logs"][int(path.split("/")[-2])]
            if log is None:
                raise RuntimeError("HTTP 410: log expired")
            return log
        if "/comments" in path:
            return []
        return RUN

    monkeypatch.setattr(t, "gh", gh)
    monkeypatch.setattr(executor, "gh", gh)
    monkeypatch.setattr(executor, "run_cmd", lambda cmd, dry: state["cmds"].append(cmd))
    monkeypatch.setattr(t, "all_jobs", lambda repo, run_id, attempts="all": state["jobs"])
    monkeypatch.setattr(t, "changed_files", lambda *a: [])
    monkeypatch.setenv("OPSJUDGE_DB", str(tmp_path / "sub/t.sqlite"))
    for name in ("TYPESAFE_API_KEY", "OPSJUDGE_NOTIFY_WEBHOOK", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)

    def add(name, log):
        i = len(state["jobs"]) + 1
        state["jobs"].append({"id": i, "name": name, "html_url": f"u/{i}", "conclusion": "failure", "run_attempt": 1})
        state["logs"][i] = log
    state["add"] = add
    return state


ARGS = ["https://github.com/o/r/actions/runs/7", "--no-llm", "--no-history", "--no-context", "--act"]


def test_two_transient_jobs_cause_one_rerun_and_two_notes(github):
    github["add"]("a", SPOT)
    github["add"]("b", SPOT)
    t.main(ARGS)
    assert [c[1:3] for c in github["cmds"]] == [["run", "rerun"], ["pr", "comment"], ["pr", "comment"]]


def test_one_unreadable_log_does_not_stop_the_other_job(github, capsys):
    github["add"]("a", None)
    github["add"]("b", SPOT)
    with pytest.raises(SystemExit) as e:
        t.main(ARGS)
    out = capsys.readouterr().out
    assert e.value.code == 1 and "log expired" in out and ["run", "rerun"] in [c[1:3] for c in github["cmds"]]


def test_jobs_over_the_limit_are_mentioned(github, capsys):
    for n in "abcd":
        github["add"](n, SPOT)
    t.main([*ARGS, "--max-jobs", "2"])
    assert "4 failed jobs; looking at the first 2" in capsys.readouterr().err
