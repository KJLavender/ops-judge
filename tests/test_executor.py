import pytest

from judge_core.cascade import Decision
from ops_judge.ci import executor, github
from ops_judge.ci.actions import Action, plan_action
from ops_judge.ci.executor import Context, comment_body, execute, followup_after_rerun, pr_number


@pytest.fixture
def gh_calls(monkeypatch):
    calls, comments = [], []
    monkeypatch.setattr(executor, "run_cmd", lambda cmd, dry_run: None if dry_run else calls.append(cmd))
    monkeypatch.setattr(executor, "gh", lambda path, raw=False: [{"id": i, "body": b} for i, b in enumerate(comments)])
    monkeypatch.delenv("OPSJUDGE_NOTIFY_WEBHOOK", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return calls, comments


def ctx(**kw):
    base = dict(repo="o/r", run_id=7, run_attempt=1, job="test", job_url="https://x/job/1", pr_number=3,
                decision={"status": "decided", "decision": "flaky_test", "confidence": 0.9, "decided_by": "llm"},
                state={"first_error_line": "AssertionError: 1 != 2", "overlapping_files": ["src/a.py"],
                       "main_pass_rate": 0.9, "main_runs_considered": 20})
    return Context(**(base | kw))


def test_rerun_then_comment_once(gh_calls):
    calls, comments = gh_calls
    out = execute(ctx(), Action("rerun", "flaky"))
    assert calls[0] == ["gh", "run", "rerun", "7", "--failed", "-R", "o/r"]
    assert calls[1][:4] == ["gh", "pr", "comment", "3"] and "<!-- ops-judge:7:test -->" in calls[1][-1]
    assert "`src/a.py`" in calls[1][-1] and len(out.done) == 2
    comments.append(calls[1][-1])  # the comment now exists on the PR
    out2 = execute(ctx(), Action("rerun", "flaky"))
    assert len(calls) == 3 and any("already has this note" in s for s in out2.skipped)


def test_better_informed_triage_updates_the_note(gh_calls):
    calls, comments = gh_calls
    unsure = {"status": "queued", "decision": None, "confidence": None, "decided_by": None}
    execute(ctx(decision=unsure), Action("needs_review", "?"))
    comments.append(calls[-1][-1])
    out = execute(ctx(), Action("rerun", "flaky"))
    assert calls[-1][:4] == ["gh", "api", "-X", "PATCH"] and "issues/comments/0" in calls[-1][4]
    assert "**flaky_test**" in calls[-1][-1] and "updated the note" in out.done[-1]


def test_never_reruns_a_rerun_and_dry_run_does_nothing(gh_calls):
    calls, _ = gh_calls
    out = execute(ctx(run_attempt=2), Action("rerun", "flaky"))
    assert "rerun: already rerun once" in out.skipped and all(c[1] != "run" for c in calls)
    calls.clear()
    out = execute(ctx(), Action("rerun", "flaky"), dry_run=True)
    assert calls == [] and all(x.startswith("[dry-run]") for x in out.done)


def test_infrastructure_reruns_and_notifies_job_summary(gh_calls, tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    out = execute(ctx(), Action("rerun", "infra", also_notify=True))
    assert "wrote job summary" in out.done and "environment/infrastructure" in summary.read_text()


def test_no_pr_and_later_attempt_are_skipped(gh_calls):
    calls, _ = gh_calls
    assert any("not attached to a pull request" in s for s in execute(ctx(pr_number=None), Action("needs_review", "?")).skipped)
    out = execute(ctx(actual_outcome="attempt 2 concluded success"), Action("rerun", "flaky"))
    assert calls == [] and out.done == []


def test_followup_only_after_our_own_note(gh_calls):
    calls, comments = gh_calls
    run = {"id": 7, "pull_requests": [{"number": 3, "base": {"repo": {"url": "https://api.github.com/repos/o/r"}}}]}
    assert followup_after_rerun("o/r", run, "test", "u").done == []      # we never commented: stay quiet
    comments.append("<!-- ops-judge:7:test --> **code_bug**")
    assert followup_after_rerun("o/r", run, "test", "u").done == []      # we never called it a flake
    for said in ("**flaky_test**", executor.RERUN_LIKELY):               # we said a rerun would fix it
        comments[0] = f"<!-- ops-judge:7:test --> {said}"
        assert len(followup_after_rerun("o/r", run, "test", "u").done) == 1
    assert "failed again after the rerun" in calls[-1][-1]


def test_pr_number_ignores_other_repos():
    run = {"pull_requests": [{"number": 9, "base": {"repo": {"url": "https://api.github.com/repos/other/x"}}},
                             {"number": 3, "base": {"repo": {"url": "https://api.github.com/repos/o/r"}}}]}
    assert pr_number("o/r", run) == 3


def test_comment_without_history_does_not_crash(gh_calls):
    calls, _ = gh_calls
    execute(ctx(state={"first_error_line": "boom", "main_pass_rate": None, "main_runs_considered": 0}), Action("needs_review", "?"))
    assert "boom" in calls[-1][-1] and "recent runs" not in calls[-1][-1]


def test_run_is_rerun_once_even_with_several_flaky_jobs(gh_calls):
    calls, _ = gh_calls
    first = execute(ctx(job="a"), Action("rerun", "flaky"))
    second = execute(ctx(job="b", rerun_requested=first.rerun_requested), Action("rerun", "flaky"))
    assert first.rerun_requested and sum(c[1:3] == ["run", "rerun"] for c in calls) == 1
    assert any("already requested" in s for s in second.skipped)
    assert "ops-judge:7:b" in calls[-1][-1]  # the second job still gets its note


def test_refused_rerun_is_reported_and_the_note_says_so(gh_calls, monkeypatch):
    calls, _ = gh_calls

    def run_cmd(cmd, dry_run):
        if cmd[1:3] == ["run", "rerun"]:
            raise RuntimeError("run 7 cannot be rerun")
        calls.append(cmd)

    monkeypatch.setattr(executor, "run_cmd", run_cmd)
    out = execute(ctx(), Action("rerun", "flaky"))
    assert not out.rerun_requested and "cannot be rerun" in out.failed[0]
    assert "could not be rerun" in calls[-1][-1] and "Rerunning" not in calls[-1][-1]


def test_failed_comment_or_webhook_does_not_raise(gh_calls, monkeypatch):
    monkeypatch.setenv("OPSJUDGE_NOTIFY_WEBHOOK", "http://127.0.0.1:1/")

    def run_cmd(cmd, dry_run):
        if cmd[1] == "pr":
            raise RuntimeError("Resource not accessible by integration")

    monkeypatch.setattr(executor, "run_cmd", run_cmd)
    out = execute(ctx(), Action("rerun", "infra", also_notify=True))
    assert len(out.failed) == 2 and any("rerun failed jobs" in x for x in out.done)


@pytest.mark.parametrize("cause,fork,headline,step", [
    ("flaky_test", False, "A rerun should fix this", "Rerunning the failed jobs once"),
    ("infrastructure", False, "A rerun should fix this", "Rerunning the failed jobs once"),
    ("flaky_test", True, "A rerun should fix this", "A maintainer can rerun"),
    ("infrastructure", True, "A rerun should fix this", "A maintainer can rerun"),
    ("code_bug", False, "problem in the code", None),
    ("environment", False, "problem in the CI setup", "looks after the CI setup"),
    (None, False, "Not sure", "A person should take a look"),
])
def test_note_opens_with_the_verdict_in_plain_words(cause, fork, headline, step):
    d = Decision(policy_id="ci_failure_class", status="decided" if cause else "queued", decision=cause,
                 confidence=0.9 if cause else None, decided_by="llm" if cause else None)
    note = comment_body(ctx(decision=d.model_dump()), plan_action(d, is_fork_pr=fork, already_rerun=False))
    first = note.split("\n")[1]
    assert first.startswith("### ") and headline in first
    assert step is None or step in note
    assert ("Rerunning" in note) == (step is not None and step.startswith("Rerunning"))
    assert cause is None or f"**{cause}**" in note  # what followup_after_rerun looks for


def test_names_from_a_fork_cannot_break_out_of_the_note():
    note = comment_body(ctx(job="x` --> @team", state={"first_error_line": "```", "overlapping_files": ["a`b.py"]}),
                        Action("needs_review", "?"))
    assert note.split("\n")[0].count("-->") == 1 and note.split("\n")[0].endswith("-->")
    assert "[`x' --> @team`]" in note and "`a'b.py`" in note and note.count("```") == 2


def test_fork_pr_is_found_by_its_head_branch(monkeypatch):
    seen = []
    base = {"repo": {"url": "https://api.github.com/repos/o/r"}}
    prs = [{"number": 4, "head": {"sha": "other"}, "base": base}, {"number": 5, "head": {"sha": "s"}, "base": base}]
    monkeypatch.setattr(github, "gh", lambda path, raw=False: seen.append(path) or prs)
    run = {"event": "pull_request", "head_branch": "fix/a&b", "head_sha": "s", "pull_requests": [],
           "head_repository": {"full_name": "me/r", "owner": {"login": "me"}}}
    found = github.fork_pull_requests("o/r", run)
    assert pr_number("o/r", {"pull_requests": found}) == 5 and "head=me%3Afix%2Fa%26b" in seen[0]
    # Not a fork, not a pull request, or the fork is gone: no lookup.
    own = {"full_name": "o/r", "owner": {"login": "o"}}
    for change in ({"head_repository": own}, {"event": "push"}, {"head_repository": None}):
        assert github.fork_pull_requests("o/r", run | change) == []
    assert len(seen) == 1
