"""Carry out a planned action against GitHub through the `gh` CLI.

Every action is idempotent: PR comments carry a hidden marker per (run, job), so a second triage of the
same failure edits nothing, and a run is rerun at most once (only from attempt 1). A step GitHub refuses is
recorded in `Outcome.failed`; it never stops the remaining steps or jobs.
"""

from __future__ import annotations

import json
import os
import subprocess
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

from .actions import Action
from .github import gh

MARKER = "<!-- ops-judge:{run_id}:{job} -->"
TRANSIENT = ("flaky_test", "infrastructure")


@dataclass
class Context:
    repo: str
    run_id: int
    run_attempt: int
    job: str
    job_url: str
    pr_number: int | None
    decision: dict
    state: dict
    actual_outcome: str | None = None
    rerun_requested: bool = False  # another job of this run already asked for it; one rerun covers all failed jobs


@dataclass
class Outcome:
    done: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    rerun_requested: bool = False

    def as_dict(self) -> dict:
        return {"done": self.done, "skipped": self.skipped, "failed": self.failed}

    def attempt(self, label: str, fn: Callable[[], object]) -> bool:
        try:
            fn()
        except (RuntimeError, OSError, ValueError) as e:
            self.failed.append(f"{label}: {e}")
            return False
        self.done.append(label)
        return True


def pr_number(repo: str, run: dict) -> int | None:
    """The run's PR in this repo (`pull_requests` may also list PRs of other repos sharing the commit)."""
    prs = [p for p in run.get("pull_requests") or [] if p["base"]["repo"]["url"].endswith(f"/repos/{repo}")]
    return prs[0]["number"] if prs else None


# The first line of the note answers the author's question: is it my code, or do I just rerun it?
HEADLINES = {
    "flaky_test": "Probably not your code. A rerun should fix this.",
    "infrastructure": "Probably not your code. A rerun should fix this.",
    "code_bug": "Probably a problem in the code. A rerun is unlikely to help.",
    "environment": "Probably a problem in the CI setup. A rerun is unlikely to help.",
}
RERUN_LIKELY = "The cause is unclear, but a rerun will probably fix this."  # decided by --rerun-above
NOT_SURE = "Not sure whether the code is broken or a rerun would fix this."


def marker_for(run_id: int, job: str) -> str:
    # Without ">" a job name cannot close the hidden comment early.
    return MARKER.format(run_id=run_id, job=job.replace(">", ""))


def code(text: str) -> str:
    """Inline code. Job and file names can come from a fork, so they must not be able to end the code span."""
    return "`" + text.replace("`", "'") + "`"


def next_step(verdict: str | None, action: Action, rerun_ok: bool) -> str | None:
    if action.kind == "rerun":
        return ("Rerunning the failed jobs once." if rerun_ok else
                "The run could not be rerun automatically. Please rerun it by hand.")
    if verdict in TRANSIENT:  # plan_action holds these back only for forks
        return "Pull requests from forks are never rerun automatically. A maintainer can rerun the failed jobs."
    if action.kind == "notify_platform":
        return "Someone who looks after the CI setup should check this."
    if action.kind == "needs_review":
        return "A person should take a look."
    return None


def comment_body(ctx: Context, action: Action, rerun_ok: bool = True) -> str:
    d, s = ctx.decision, ctx.state
    verdict = d["decision"] if d["status"] == "decided" else None
    by_chance = d.get("basis") == "rerun_fixes_it"
    headline = RERUN_LIKELY if verdict and by_chance else HEADLINES.get(verdict, NOT_SURE)
    looked = f"ops-judge looked at the failed job [{code(ctx.job)}]({ctx.job_url})."
    # followup_after_rerun looks for the bold cause or RERUN_LIKELY to see what this note said.
    if verdict and by_chance:
        # No cause here: `verdict` is only the likeliest of the transient ones, and another cause may have scored higher.
        looked += f" Estimated chance that a rerun fixes it: {d['confidence']:.0%} (decided by {d['decided_by']})."
    elif verdict:
        looked += f" Cause: **{verdict}** (confidence {d['confidence']:.2f}, decided by {d['decided_by']})."
    lines = [marker_for(ctx.run_id, ctx.job), f"### {headline}", ""]
    if step := next_step(verdict, action, rerun_ok):
        lines += [step, ""]
    lines += [looked, ""]
    if s.get("first_error_line"):
        lines += ["First error:", "```", s["first_error_line"][:300].replace("```", "'''"), "```"]
    if s.get("overlapping_files"):
        lines.append("The stack trace touches files changed in this PR: " + ", ".join(code(f) for f in s["overlapping_files"][:5]))
    if s.get("main_pass_rate") is not None:
        lines.append(f"This job passed {s['main_pass_rate']:.0%} of {s['main_runs_considered']} recent runs on the default branch.")
    lines.append("\n<sub>Automated triage; it can be wrong.</sub>")
    return "\n".join(lines)


def find_comment(repo: str, pr: int, marker: str) -> dict | None:
    try:
        comments = gh(f"repos/{repo}/issues/{pr}/comments?per_page=100")
    except RuntimeError:
        return None
    return next((c for c in comments if marker in (c.get("body") or "")), None)


def already_commented(repo: str, pr: int, marker: str) -> bool:
    return find_comment(repo, pr, marker) is not None


def run_cmd(cmd: list[str], dry_run: bool) -> None:
    if dry_run:
        return
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[:300])


def notify(ctx: Context, text: str, dry_run: bool) -> str:
    """Slack-compatible webhook if OPSJUDGE_NOTIFY_WEBHOOK is set, else the GitHub Actions job summary."""
    hook = os.environ.get("OPSJUDGE_NOTIFY_WEBHOOK")
    if hook:
        if not dry_run:
            req = urllib.request.Request(hook, data=json.dumps({"text": text}).encode(), headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).read()
        return "notified webhook"
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        if not dry_run:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write(text + "\n\n")
        return "wrote job summary"
    return "no notify target (set OPSJUDGE_NOTIFY_WEBHOOK)"


def execute(ctx: Context, action: Action, dry_run: bool = False) -> Outcome:
    out = Outcome()
    tag = "[dry-run] " if dry_run else ""
    if ctx.actual_outcome:
        out.skipped.append(f"run already has a later attempt ({ctx.actual_outcome}); nothing to do")
        return out

    rerun_ok = True
    if action.kind == "rerun":
        if ctx.run_attempt > 1:
            out.skipped.append("rerun: already rerun once")
        elif ctx.rerun_requested:
            out.skipped.append("rerun: already requested for this run")
        else:
            rerun_ok = out.rerun_requested = out.attempt(
                f"{tag}rerun failed jobs of run {ctx.run_id}",
                lambda: run_cmd(["gh", "run", "rerun", str(ctx.run_id), "--failed", "-R", ctx.repo], dry_run))

    if action.kind == "notify_platform" or action.also_notify:
        text = f"ops-judge: {ctx.repo} job `{ctx.job}` failed with an environment/infrastructure problem: " \
               f"{ctx.state.get('first_error_line', '')[:200]} ({ctx.job_url})"
        try:
            result = notify(ctx, text, dry_run)
            (out.skipped if result.startswith("no notify target") else out.done).append(tag + result)
        except (OSError, ValueError) as e:
            out.failed.append(f"notify: {e}")

    # Every outcome is explained on the PR (once), so the author knows what happened and why.
    if ctx.pr_number is None:
        out.skipped.append("comment: run is not attached to a pull request in this repo")
    else:
        marker = marker_for(ctx.run_id, ctx.job)
        body = comment_body(ctx, action, rerun_ok)
        existing = find_comment(ctx.repo, ctx.pr_number, marker)
        if existing is None:
            out.attempt(f"{tag}commented on PR #{ctx.pr_number}",
                        lambda: run_cmd(["gh", "pr", "comment", str(ctx.pr_number), "-R", ctx.repo, "--body", body], dry_run))
        elif existing.get("body") == body:
            out.skipped.append(f"comment: PR #{ctx.pr_number} already has this note")
        else:
            # One note per failed job, kept current: a later, better-informed triage edits it in place.
            out.attempt(f"{tag}updated the note on PR #{ctx.pr_number}", lambda: run_cmd(
                ["gh", "api", "-X", "PATCH", f"repos/{ctx.repo}/issues/comments/{existing['id']}", "-f", f"body={body}"], dry_run))
    return out


def followup_after_rerun(repo: str, run: dict, job: str, job_url: str, dry_run: bool = False) -> Outcome:
    """Called when attempt 2+ of a run fails: a job ops-judge called flaky that fails again is a real bug."""
    out = Outcome()
    pr = pr_number(repo, run)
    if pr is None:
        return out
    marker = marker_for(run["id"], job)
    followup = marker_for(run["id"], job + ":followup")
    note = find_comment(repo, pr, marker)
    called_transient = bool(note) and any(s in note["body"] for s in (RERUN_LIKELY, *(f"**{c}**" for c in TRANSIENT)))
    if called_transient and not already_commented(repo, pr, followup):
        body = f"{followup}\n**ops-judge**: [{code(job)}]({job_url}) failed again after the rerun, so this is probably " \
               f"not a flake. Treating it as a code problem."
        out.attempt(f"{'[dry-run] ' if dry_run else ''}follow-up comment on PR #{pr}",
                    lambda: run_cmd(["gh", "pr", "comment", str(pr), "-R", repo, "--body", body], dry_run))
    return out
