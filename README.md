# ops-judge

**English** | [繁體中文](README.zh-TW.md)

When a CI job (an automated build or test run, here on GitHub Actions) fails, someone has to work out whether their change broke it, or whether it was a flake (a random failure) that a rerun would fix. ops-judge makes that call: rerun it, send it to a person, or pass it on to whatever fixes code. It does not edit code or open pull requests itself.

It tries the cheap things first. A regex can tell you the disk is full. A small model on your own machine can often tell you the npm registry was down. Only the unclear cases go to an LLM, and the ones the LLM isn't sure about go to a person.

You can browse all 287 evaluated failures here: https://kjlavender.github.io/ops-judge/

## Add it to your repository

Save this as `.github/workflows/ops-judge.yml` on your default branch, and put the name of your own CI workflow in `workflows`:

```yaml
name: ops-judge
on:
  workflow_run:
    workflows: [CI]            # the name of your CI workflow
    types: [completed]
permissions:
  actions: write               # rerun failed jobs
  pull-requests: write         # comment on the PR
  issues: write
  contents: read
jobs:
  triage:
    if: github.event.workflow_run.conclusion == 'failure'
    runs-on: ubuntu-latest
    steps:
      - uses: KJLavender/ops-judge@v0.1.1
        with:
          claude-oauth-token: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
          rerun-above: "0.7"           # also rerun when the cause is unclear but a rerun would probably fix it
```

Then run `claude setup-token` and save the result as a repository secret named `CLAUDE_CODE_OAUTH_TOKEN`. This uses your Claude subscription. Without the secret it still runs, but only a few fixed rules decide, so most failures get "not sure".

When CI fails on a pull request, it leaves a comment that starts with one of these:

- Probably not your code. A rerun should fix this. (It also reruns the failed jobs once, except on pull requests from forks.)
- Probably a problem in the code. A rerun is unlikely to help.
- Probably a problem in the CI setup. A rerun is unlikely to help.
- The cause is unclear, but a rerun will probably fix this. (It reruns these too.)
- Not sure whether the code is broken or a rerun would fix this.

The `rerun-above` line is there because the tool is careful without it: 199 of the 287 failures I tested got "not sure". With it, 21 did, and about one rerun in seven was wasted. Remove the line if you would rather have a person look at the unclear ones. It needs the LLM, so without the secret it does nothing.

Below that first line come the first error and the cause it settled on. Everything else it does is described [further down](#use-it-on-your-repository).

## What it looks like

Point it at any public GitHub Actions run. This run failed on the first attempt and passed on the second. ops-judge only sees the first attempt.

```
$ ops-judge triage https://github.com/sveltejs/kit/actions/runs/40762220138

▶ sveltejs/kit  run 40762220138  ·  bun

1. Facts (precomputed, 422 log lines → 29-line excerpt)
  first error        Error: Process from config.webServer was not able to start. Exit code: 1
  touches PR files   False
  main history       pass rate 90% over 29 runs · 3 failures, 1 fixed by rerun
  error seen on main True

2. Cascade
  rule   no answer
  jev    skipped: no TYPESAFE_API_KEY and no --jev URL
  llm    code_bug        ██████·············· 0.30  escalate
         flaky_test 0.25   unknown 0.23
  human  no answer → queued for review (#3)

3. Decision
  queued  by -  ·  P(rerun fixes it) 0.27  ·  5.3s judging  ·  $0.0110
  action: needs_review — undecided (queued); waiting for a human
  what actually happened: attempt 2 concluded success (the decision above did not see this)
```

The LLM wasn't sure (its top answer scored 0.30), so it handed the case to a person instead of guessing. The rerun did fix it.

With `--rerun-above 0.7`, ops-judge also asks a simpler question: whatever the cause, would a rerun fix it? On the same run (a later try, and the LLM's numbers differ a little each time):

```
  llm    flaky_test      ███████████········· 0.53  escalate
         code_bug 0.20   unknown 0.16
         P(rerun fixes it) 0.55 raw, 0.86 calibrated  accept
  action: rerun — 86% chance that a rerun fixes it
```

This is off by default. What it changes, and what it costs, is in the evaluation below.

## How it decides

```
rule (regex) → decision model (Kev-4B locally, or Jev) → LLM → human queue
```

A decision model is a small model that answers pick-one questions and returns a probability for each option. Jev is TypeSafe's hosted one. Kev-4B is an open one you can run yourself. Each tier returns a probability for every answer, not just a label. Thresholds live in YAML (`policies/ci.yaml`):

- `flaky_test` needs 0.85. The other causes need 0.7. `flaky_test` and `infrastructure` lead to an automatic rerun.
- With `--rerun-above P`, a case that no single cause explains well enough is still rerun if the calibrated chance that a rerun fixes it is at least P.
- `unknown` always goes up a tier.
- Runs from fork pull requests are never rerun automatically, because anyone can put text in a fork's logs.

Every decision is written to a SQLite audit log with each tier's answer, the latency and the cost.

The model never sees a raw 3,000-line log. Preprocessing cuts the log at the failed step (what comes after is cleanup noise) and keeps GitHub's `##[error]` annotation. It also works out some facts in advance: whether the stack trace touches files the pull request changed, how often this job failed on `main` in the previous two weeks, and whether a rerun fixed it there. A small model can't reliably count or compare dates, so it gets the answers instead of the raw data.

## Does it work?

I used GitHub's own rerun history as the answer key. If a job failed and then passed when someone clicked "re-run", a rerun would have fixed it. If it failed again, it wouldn't. That gave 447 failed jobs from 14 repos (airflow, deno, sveltejs/kit, vue, cpython, ruff, sentry-python, k6, pydantic, electron/forge, superset, TypeScript, transformers, langchain), and 287 after removing duplicates. The judge only sees what existed before the rerun.

"Calibrated" means the model's stated confidence was adjusted to match how often it was right. It is fitted on known outcomes and checked on runs the fit had not seen, averaged over 20 random splits.

| | accuracy |
|---|---|
| Always say "rerun" | 80.5% |
| LLM, raw probabilities | 63.1% |
| LLM, calibrated | 82.9% |
| LLM, calibrated on the other repos only | 81.9% |
| Kev-4B (runs on your own machine), calibrated | 80.3% |

So the LLM beats "always rerun" by two points or so, and on a repo it has never seen the lead is too small to be sure of. When it is at least 90% sure it is right 91% of the time, on 35% of the failures. Always rerunning those same failures would be right 86% of the time.

Accuracy is not the whole story, though. This is what the tool would do with the 287 cases:

| | rerun automatically | of those, the rerun worked | sent to a person |
|---|---|---|---|
| Default | 71 | 90% | 199 (a rerun would have fixed 162 of them) |
| `--rerun-above 0.7` | 249 | 86% | 21 |
| `--rerun-above 0.7`, calibrated on the other repos only | 251 | 84% | 19 |

The remaining 17 are called a code bug or an environment problem. The table counts fork pull requests too, which the tool would only comment on. The default is careful and hands most cases to a person. The option takes most of that work away, and about one rerun in seven is wasted. A failure that comes back after the rerun gets a follow-up note on the pull request.

Three things surprised me:

- The raw LLM is worse than always saying "rerun". Calibration was the single biggest improvement: 63% to 83%.
- More context didn't help. I added the failing test's own history, the same error on other branches, GitHub incidents, and whether the error sits in changed lines. AUROC (how well the model ranks cases that a rerun fixes above ones it doesn't; 0.5 is chance) moved from 0.729 to 0.736. Splitting the question into two yes/no questions made both models worse.
- Whether it is worth running depends on what a person's time costs. If looking into a failure takes 15 minutes, "always rerun" is already close to the best and the model saves about 3%. At 5 minutes it saves about 9%. It helps on repos where failures have mixed causes (sveltejs/kit, ruff, a little on airflow) and adds little where nearly everything is a flake.

The first version of my labels was wrong. I labelled by whether the whole run passed on rerun, but a run can stay red because of one job while another job passed. Labelling each job by its own last attempt fixed 23 cases.

An earlier version of this README said 84.3%. That came from a single random split, which turned out to be the luckiest of the 50 I later tried, and it let jobs of the same run end up on both sides of the split.

## Alerts

The same cascade decides whether an alert should wake someone up. There are two ways to run it:

- `ops-judge alerts watch` polls Prometheus (a metrics and alerting system), with no Alertmanager needed.
- `ops-judge alerts serve` receives webhooks from Alertmanager (Prometheus's alert router).

For each new alert it works out the facts first: the service's request error ratio and p95 latency (the time under which 95% of requests finish), available replicas, which other alerts are firing, and how recently it was deployed. Then it routes the alert. It pages now, marks it `digest` (not urgent), or mutes it because an alert on the same service already paged and is still firing. If no model can decide, or Prometheus can't be read, it pages anyway. An alert that keeps firing is handled once.

Set `OPSJUDGE_PAGE_WEBHOOK` to a Slack-compatible URL to get each page posted there. A page that doesn't get through is sent again until it does. `digest` and muted alerts are only printed and written to the audit log; nothing sends them to you yet.

If `watch` can't reach Prometheus for four checks in a row, it posts that nobody is watching the alerts.

I tested it on a k3s cluster (small Kubernetes) at home. It ran a small "shop" service with synthetic traffic and seven alert rules, and I injected eight kinds of faults, twice. This is the live output from the second round:

```
$ ops-judge alerts watch --prometheus http://127.0.0.1:19090 --namespace ops-judge-lab
21:33:20 PAGE   ShopHighErrorRate        shop     err=56% p95=0.048s replicas=2/2  decided by llm, severity 3
21:35:34 PAGE   ShopHighErrorRate        shop     err=6% p95=0.048s replicas=2/2  decided by llm, severity 2
21:38:12 PAGE   ShopSlowResponses        shop     err=0% p95=2.244s replicas=2/2  decided by fallback (fail closed), severity 2
21:41:38 PAGE   ShopDown                 shop     err=- p95=- replicas=0/0  decided by rule, severity 4
21:44:13 digest ShopPodRestarted         shop     err=0% p95=0.048s replicas=2/2  no user impact, severity 0
21:47:37 digest ShopHighMemory           shop     err=0% p95=0.048s replicas=2/2  no user impact, severity 0
21:50:41 digest BatchWorkerRestarted     batch    err=0% p95=0.048s replicas=1/1  no user impact, severity 0
```

Over both rounds there were 14 alerts, 8 of them during faults that affected users:

| | pages | pages with no user impact | incidents missed |
|---|---|---|---|
| Page on every alert | 14 | 6 | 0 |
| Page on `severity: critical` only | 6 | 0 | 2 (both slow-response incidents) |
| ops-judge | 8 | 0 | 0 |

Eight incidents is a small sample. Zero misses out of eight still allows a true miss rate of up to about 37%. The slow-response alert paged because the LLM wasn't sure and the gate fails closed, not because the model got it right.

The lab (`k8s/alert-lab.yaml`) and the scripts that inject faults and score the results (`scripts/alert_lab.py`, `scripts/eval_alerts.py`) are in the repo. You can rerun the test on any cluster that has kube-prometheus-stack.

The first version muted any second page for a service within 30 minutes. In the lab that swallowed four separate incidents, because each started a few minutes after the previous one ended. Muting now applies only while the alert that paged is still firing.

## Where it fits

ops-judge is the triage step, not the repair step. Put it in front of something that fixes code, such as Copilot coding agent or a self-healing agent like [AIOps-v2](https://github.com/KJLavender/AIOps-v2). Triage filters out the failures that only needed a rerun, so the repair agent only works on ones that are really broken.

```
CI failure → ops-judge
               ├ transient   → rerun
               ├ environment → tell the platform team
               ├ code bug    → repair agent → tests, human review
               └ unsure      → human
```

## Use it on your repository

The setup is [at the top](#add-it-to-your-repository); [`examples/workflows/ops-judge.yml`](examples/workflows/ops-judge.yml) is the same file with the optional settings. When a watched workflow fails, it triages the failed jobs (the first three; change that with `extra-args: "--max-jobs 10"`) and acts on the decision:

- Transient (flaky test, infrastructure): rerun the failed jobs once.
- Environment or infrastructure: also post to `OPSJUDGE_NOTIFY_WEBHOOK` (Slack-compatible), or to the job summary if that is not set.
- Every case: one note on the pull request explaining the call, edited in place if a later triage knows more.
- A job it called transient that fails again after the rerun gets a follow-up saying it is probably a real problem.
- Runs from fork pull requests are never rerun automatically.

The example sets `rerun-above: "0.7"`, which also reruns failures whose cause is unclear but that a rerun would probably fix. The Action leaves this off unless you set it. Remove it if you want to see its calls first.

For the LLM tier, add a `CLAUDE_CODE_OAUTH_TOKEN` secret (create it with `claude setup-token`). Without it only the rule tier runs, and unclear cases are handed to a person, which is what you want from a gate that can't see well.

The [`demo/`](demo/README.md) folder is a tiny project with two failures you can trigger yourself. It used to be a separate repository, [ops-judge-demo](https://github.com/KJLavender/ops-judge-demo), and these two pull requests there show what ops-judge did:

- In [#1](https://github.com/KJLavender/ops-judge-demo/pull/1), the first CI attempt hit a simulated registry outage. ops-judge called it infrastructure (0.81), reran it, and attempt 2 passed.
- In [#2](https://github.com/KJLavender/ops-judge-demo/pull/2), a change broke a test. It called it a code bug (0.78), explained why on the PR, and did not rerun. When #2 was rerun by hand and failed again, it stayed quiet, because it had never called that one a flake.

### Cases it wasn't sure about

Each run uploads its database (audit log and open cases) as an artifact called `ops-judge-audit`. It contains log excerpts, and anyone who can read the repository's Actions can download it. To answer the open cases, fetch it and use `ops-judge review`:

```bash
gh run download <run-id> -n ops-judge-audit -D audit   # the ops-judge run, not the failed one
ops-judge review import audit/triage.sqlite            # copy its open cases into your local database
ops-judge review list
ops-judge review show 3
ops-judge review label 3 flaky_test
ops-judge review export > labels.jsonl                 # answered cases, for evaluation or calibration
```

An answer is used again only when exactly the same facts and log excerpt come up. Nothing learns from your answers by itself.

`ops-judge doctor` checks the gh login, the `claude` command and the decision-model endpoint.

## Run it

You need Python 3.11+.

```bash
pip install -e ".[dev]"
python -m pytest                      # 93 tests, no network

ops-judge triage <run-url>            # needs an authenticated gh CLI
ops-judge triage <run-url> --jev http://127.0.0.1:8094/v1/systemone   # add a local decision model
ops-judge triage <run-url> --no-history --no-context                  # faster
ops-judge triage <run-url> --rerun-above 0.7                          # also rerun unclear but likely transient failures
ops-judge triage <run-url> --dry-run                                  # show what --act would do
ops-judge triage <run-url> --act                                      # really rerun / comment / notify
ops-judge doctor
```

The LLM tier calls the local `claude` command, so it runs on a Claude subscription with no API key. The decision-model tier speaks the System One API. TypeSafe's hosted Jev and llama.cpp's `llama-server` (`/v1/systemone`) both implement it, and Kev-4B, Laya and Julia-1 run locally through `llama-server`.

| Variable | Default | |
|---|---|---|
| `TYPESAFE_API_KEY` | | hosted Jev; not needed for a local llama-server |
| `JEV_BASE_URL` | `https://api.typesafe.ai/v1/systemone` | |
| `JEV_TIMEOUT` | `10` | seconds; raise it for CPU-only local models |
| `OPSJUDGE_LLM_MODEL` | `claude-sonnet-5-5` | |
| `OPSJUDGE_LLM_EFFORT` | `medium` | |
| `OPSJUDGE_DB` | `data/triage.sqlite` | audit log and review queue of the CI command |
| `OPSJUDGE_NOTIFY_WEBHOOK` | | Slack-compatible URL for CI notifications |
| `OPSJUDGE_PAGE_WEBHOOK` | | Slack-compatible URL for alert pages |

To reproduce the evaluation (`data/` is git-ignored, so these scripts create it):

```bash
python scripts/collect_reruns.py apache/airflow denoland/deno ... --pages 30   # list the repos you want
python scripts/collect_context.py && python scripts/collect_history.py && python scripts/collect_context.py
python scripts/build_dataset.py data/reruns.jsonl
python scripts/eval_reruns.py --judges llm,kev@http://127.0.0.1:8094/v1/systemone
python scripts/experiments.py
python scripts/fit_calibrator.py      # writes policies/ci_calibrators.json, used by --rerun-above
python scripts/build_site.py
```

## Limits

- I haven't run the hosted Jev tier, because I don't have an API key. Both `https://api.typesafe.ai/v1/systemone` (the default, and the endpoint in TypeSafe's documentation) and `jevtypesafeai.com` answer with "API key required". A `jv_live_…` key belongs to the second one. `ops-judge doctor` tells you which you have. Kev-4B stands in locally.
- The CI cases are all failures that someone chose to rerun, so the 80.5% is higher than it would be among all failures. The calibration inherits this: expect the chance shown by `--rerun-above` to be too optimistic on your repository.
- That calibration was fitted on `claude-sonnet-5-5` with medium effort. With another `OPSJUDGE_LLM_MODEL` the option switches itself off and says so.
- 287 CI cases and 14 lab alerts are small samples, and a few repos dominate the CI set.
- The alert lab injects faults with `kubectl` rather than Chaos Mesh, and its rules assume a service exposes `http_requests_total` and `http_request_duration_seconds`. The error ratio and latency are measured per namespace, so in a namespace with many services one failing service is diluted by the others.

## Layout

The judges (rules, decision model, LLM, human queue), policies, cascade, audit store and calibration live in a separate package, [judge-core](https://github.com/KJLavender/judge-core), which `pip install` fetches from GitHub.

```
ops_judge/ci/         log extraction, facts, context facts, GitHub access, actions and their execution
ops_judge/alerts/     Prometheus client, alert facts, routing, watch / webhook service
ops_judge/triage.py   the CI command
ops_judge/review.py   answering the open cases
action.yml, examples/workflows/   the GitHub Action
demo/                 a tiny project to try the Action on (run by .github/workflows/demo-*.yml)
k8s/alert-lab.yaml    the alert lab
policies/             YAML policies, calibration for --rerun-above
scripts/              data collection, evaluation, experiments, site build
site/, docs/          case explorer template and the built page
```

## License

MIT, see [LICENSE](LICENSE).
