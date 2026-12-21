"""Alert triage service.

  ops-judge alerts watch --prometheus http://127.0.0.1:9090     poll Prometheus (no Alertmanager needed)
  ops-judge alerts serve --prometheus http://... --port 9095     receive Alertmanager webhooks

Each newly firing alert: facts -> cascade (rule -> decision model -> LLM; fail closed = page) -> route
(page / digest / mute). Pages go to OPSJUDGE_PAGE_WEBHOOK (Slack-compatible) when set; everything is
printed and written to the audit log. Anything that breaks on the way (metrics unreadable, a crash) pages,
and a page the webhook refused is sent again until it gets through.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from judge_core import Cascade, Decision, JevJudge, LLMJudge, RuleJudge, Store, load_policies
from judge_core.judges.llm import claude_cli_runner
from judge_core.types import JudgeError, JudgeRequest, JudgeResult

from .facts import AlertHistory, build_state
from .prom import Prometheus
from .route import ongoing, route

ROOT = Path(__file__).resolve().parents[2]
LLM_TIMEOUT_S = 60     # a page must not wait minutes for a hung CLI; on timeout the gate fails closed
SEND_ATTEMPTS, RETRY_DELAY_S = 3, 1.0
BLIND_AFTER = 4        # failed polls in a row before saying that nobody is watching the alerts


class _Skipped:
    def __init__(self, name: str, reason: str):
        self.name, self.reason = name, reason

    def judge(self, req: JudgeRequest) -> JudgeResult:
        raise JudgeError(f"skipped: {self.reason}")


class _NoMetrics:
    """Stands in for Prometheus when it cannot be read: every fact is unknown."""

    def value(self, expr: str) -> None:
        return None


class AlertTriage:
    def __init__(self, prom: Prometheus, jev_url: str | None = None, use_llm: bool = True, store: Store | None = None):
        policies = load_policies(ROOT / "policies/alerts.yaml")
        if jev_url:
            jev = JevJudge(url=jev_url)
        elif os.environ.get("TYPESAFE_API_KEY"):
            jev = JevJudge()
        else:
            jev = _Skipped("jev", "not configured")
        llm = (LLMJudge(claude_cli_runner(timeout=LLM_TIMEOUT_S)) if use_llm and shutil.which("claude")
               else _Skipped("llm", "no claude CLI or --no-llm"))
        (ROOT / "data").mkdir(exist_ok=True)
        self.store = store or Store(ROOT / "data/alerts_audit.sqlite")
        self.cascade = Cascade(policies, {"rule": RuleJudge.from_policies(policies), "jev": jev, "llm": llm}, self.store)
        self.prom, self.history = prom, AlertHistory()
        # All keyed by the alert's label set. The lock guards these, never a model call or a webhook.
        self.lock = threading.Lock()
        self.seen: dict[str, str] = {}      # handled -> startsAt of that firing
        self.paged: dict[str, dict] = {}    # paged and delivered -> labels
        self.unsent: dict[str, dict] = {}   # decided to page, webhook refused it -> result to send again
        self.inflight: set[str] = set()

    def process(self, alerts: list[dict], firing: list[dict]) -> list[dict]:
        """Handle the alerts not handled yet. `firing` is everything firing now, for context and muting.
        A result with a `delivery_error` still needs another call."""
        results = []
        for a in alerts:
            k, start = key(a), a.get("startsAt", "")
            with self.lock:
                if self.seen.get(k) == start:
                    continue
                if k in self.inflight:  # e.g. Alertmanager gave up waiting and sent it again
                    results.append({"pending": True, "delivery_error": "still being handled"})
                    continue
                self.inflight.add(k)
                res = self.unsent.get(k)
            try:
                res = res or self.handle(a, firing)
                error = notify_page(res["state"], res["route"]) if res["route"]["kind"] == "page" else None
                with self.lock:
                    if error:
                        self.unsent[k] = res
                    else:
                        self.seen[k] = start
                        self.unsent.pop(k, None)
                        if res["route"]["kind"] == "page":
                            self.paged[k] = a["labels"]
                results.append(res | {"delivery_error": error})
            finally:
                with self.lock:
                    self.inflight.discard(k)
        return results

    def resolve(self, alerts: list[dict]) -> None:
        self._forget({key(a) for a in alerts})

    def keep_only(self, firing: list[dict]) -> None:
        """Forget every alert that is no longer firing, so that it counts as new when it comes back."""
        now = {key(a) for a in firing}
        with self.lock:
            gone = (set(self.seen) | set(self.unsent)) - now
        self._forget(gone)

    def _forget(self, keys: set[str]) -> None:
        with self.lock:
            for k in keys:
                for d in (self.seen, self.paged, self.unsent):
                    d.pop(k, None)

    def handle(self, alert: dict, firing: list[dict], now: float | None = None) -> dict:
        now = now or time.time()
        problem = ""
        try:
            state = build_state(alert, self.prom, self.history, now=now, firing=firing)
            out = self.cascade.run(state, context={"alert": alert.get("labels", {})})
            page, severity = out["alert_page"], out["alert_severity"]
        except Exception as e:  # noqa: BLE001 - whatever broke, an alert nobody judged must page
            problem = f"{type(e).__name__}: {e}"[:200]
            state = build_state(alert, _NoMetrics(), self.history, now=now, firing=firing)
            page = Decision(policy_id="alert_page", status="fallback", decision=True, tiers=[{"error": problem}])
            severity = Decision(policy_id="alert_severity", status="unscored")
            self._audit_failure(state, page)
        with self.lock:
            r = route(page, severity, ongoing(list(self.paged.values()), alert.get("labels", {}), firing))
        if problem:
            r.reason += f"; {problem}"
        self.history.add(state["alert"], state["service"], now)
        return {"state": state, "page": page.model_dump(), "severity": severity.model_dump(), "route": vars(r)}

    def _audit_failure(self, state: dict, page: Decision) -> None:
        try:
            self.store.log_decision(page.policy_id, JudgeRequest(state=state, questions=[]).input_hash(), True,
                                    "fallback", [], page.tiers, 0.0, 0.0)
        except Exception as e:  # noqa: BLE001 - the store may be what broke; the page matters more
            print(f"could not write the audit log: {e}", file=sys.stderr, flush=True)


def post_json(url: str, text: str) -> None:
    req = urllib.request.Request(url, data=json.dumps({"text": text}).encode(), headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).read()


def send(text: str) -> str | None:
    """Post to the page webhook, if there is one. Returns the error when it did not get through."""
    hook = os.environ.get("OPSJUDGE_PAGE_WEBHOOK")
    if not hook:
        return None
    error = None
    for attempt in range(SEND_ATTEMPTS):
        if attempt:
            time.sleep(RETRY_DELAY_S)
        try:
            post_json(hook, text)
            return None
        except Exception as e:  # noqa: BLE001 - any failure means the page did not arrive
            error = f"{type(e).__name__}: {e}"[:200]
    return error


def notify_page(state: dict, r: dict) -> str | None:
    return send(f":rotating_light: {state['alert']} on {state['service'] or '?'}: {state['summary']} ({r['reason']})")


def show(res: dict) -> None:
    if res.get("pending"):
        return
    s, r = res["state"], res["route"]
    tag = {"page": "PAGE  ", "digest": "digest", "mute": "mute  "}[r["kind"]]

    def val(x, fmt="{}"):
        return "-" if x is None else fmt.format(x)

    print(f"{time.strftime('%H:%M:%S')} {tag} {s['alert']:<24} {s['service']:<8} "
          f"err={val(s['user_request_error_ratio_1m'], '{:.0%}')} p95={val(s['user_request_p95_latency_s'], '{}s')} "
          f"replicas={val(s['replicas_available'])}/{val(s['replicas_wanted'])}  {r['reason']}"
          + (f"  NOT DELIVERED, will retry ({res['delivery_error']})" if res.get("delivery_error") else ""), flush=True)


def key(alert: dict) -> str:
    return json.dumps(alert.get("labels", {}), sort_keys=True)


def only_firing(alerts: list[dict]) -> list[dict]:
    return [a for a in alerts if a.get("state") == "firing"]


class Watcher:
    def __init__(self, triage: AlertTriage, prom: Prometheus, namespace: str | None = None):
        self.triage, self.prom, self.namespace = triage, prom, namespace
        self.failures, self.told = 0, False

    def poll(self) -> None:
        try:
            firing = only_firing(self.prom.alerts())
        except Exception as e:  # noqa: BLE001 - keep watching through any outage
            self.failures += 1
            print(f"{time.strftime('%H:%M:%S')} cannot read alerts from Prometheus: {e}", file=sys.stderr, flush=True)
            if self.failures >= BLIND_AFTER and not self.told:
                self.told = send(f":warning: ops-judge cannot reach Prometheus ({e}); alerts are not being watched") is None
            return
        self.failures, self.told = 0, False
        self.triage.keep_only(firing)
        mine = [a for a in firing if not self.namespace or a["labels"].get("namespace") == self.namespace]
        for r in self.triage.process(mine, firing):
            show(r)


def watch(args) -> None:
    prom = Prometheus(args.prometheus)
    w = Watcher(AlertTriage(prom, args.jev, not args.no_llm), prom, args.namespace)
    print(f"watching {args.prometheus} every {args.interval}s", flush=True)
    while True:
        w.poll()
        time.sleep(args.interval)


def make_server(t: AlertTriage, prom: Prometheus, port: int, host: str = "") -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                alerts = [{"labels": a.get("labels") or {}, "annotations": a.get("annotations") or {}, "state": a.get("status"),
                           "startsAt": a.get("startsAt", "")} for a in body.get("alerts", [])]
            except (ValueError, AttributeError, TypeError):
                return self.reply(400, {"error": "expected an Alertmanager webhook payload"})
            t.resolve([a for a in alerts if a["state"] == "resolved"])
            new = only_firing(alerts)
            try:
                # One webhook carries one Alertmanager group; Prometheus knows everything that is firing.
                firing = only_firing(prom.alerts())
            except Exception:  # noqa: BLE001 - fall back to the group we were sent
                firing = new
            results = t.process(new, firing)
            for r in results:
                show(r)
            # Not 2xx = Alertmanager sends the group again; what already went out is skipped then.
            ok = not any(r["delivery_error"] for r in results)
            self.reply(200 if ok else 503, [r["route"] for r in results if "route" in r])

        def reply(self, code: int, payload) -> None:
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    return ThreadingHTTPServer((host, port), Handler)


def serve(args) -> None:
    prom = Prometheus(args.prometheus)
    server = make_server(AlertTriage(prom, args.jev, not args.no_llm), prom, args.port)
    print(f"Alertmanager webhook on :{args.port}/ (receiver url: http://<host>:{args.port}/)", flush=True)
    server.serve_forever()


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(prog="ops-judge alerts")
    ap.add_argument("mode", choices=["watch", "serve"])
    ap.add_argument("--prometheus", default=os.environ.get("PROMETHEUS_URL", "http://127.0.0.1:9090"))
    ap.add_argument("--jev", help="System One endpoint for the decision-model tier")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--interval", type=float, default=15)
    ap.add_argument("--namespace", help="only alerts from this namespace (watch mode)")
    ap.add_argument("--port", type=int, default=9095)
    args = ap.parse_args(argv)
    try:
        (watch if args.mode == "watch" else serve)(args)
    except KeyboardInterrupt:
        sys.exit(0)
