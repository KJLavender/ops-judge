"""The alert service end to end: what happens around the judges when things break or repeat."""

import json
import threading
import urllib.error
import urllib.request

import pytest

from judge_core.store import Store
from ops_judge.alerts import watch as w


class FakeProm:
    """No metrics at all (so nothing can be judged and the gate fails closed), plus a list of firing alerts."""

    def __init__(self, firing=(), down=False):
        self.firing, self.down = list(firing), down

    def value(self, expr):
        if self.down:
            raise urllib.error.URLError("prometheus down")
        return None

    def alerts(self):
        if self.down:
            raise urllib.error.URLError("prometheus down")
        return self.firing


def alert(name, svc="shop", **labels):
    return {"labels": {"alertname": name, "namespace": "lab", "service": svc} | labels, "annotations": {}, "state": "firing"}


@pytest.fixture
def sent(monkeypatch):
    """Webhook deliveries; set sent.fail = True to make the webhook refuse them."""
    class Sent(list):
        fail = False

    out = Sent()

    def post(url, text):
        if out.fail:
            raise urllib.error.URLError("webhook down")
        out.append(text)

    monkeypatch.setattr(w, "post_json", post)
    monkeypatch.setattr(w, "RETRY_DELAY_S", 0)
    monkeypatch.setenv("OPSJUDGE_PAGE_WEBHOOK", "http://hook")
    return out


def service(prom, tmp_path=None):
    return w.AlertTriage(prom, use_llm=False, store=Store(tmp_path / "a.sqlite" if tmp_path else ":memory:"))


def kinds(results):
    return [r["route"]["kind"] for r in results]


def test_store_works_from_other_threads(tmp_path):
    store, errors = Store(tmp_path / "a.sqlite"), []

    def write():
        try:
            for _ in range(20):
                store.log_decision("p", "h", True, "rule", [], [], 0.0, 0.0)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=write) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and len(store.decisions()) == 160


def test_prometheus_down_pages_anyway(sent):
    t = service(FakeProm(down=True))
    r = t.process([alert("A")], [alert("A")])[0]
    assert r["route"]["kind"] == "page" and "fail closed" in r["route"]["reason"]
    assert len(sent) == 1 and len(t.store.decisions("alert_page")) == 1


def test_crash_in_the_judges_pages_anyway(sent, monkeypatch):
    t = service(FakeProm())
    monkeypatch.setattr(t.cascade, "run", lambda *a, **k: 1 / 0)
    assert kinds(t.process([alert("A")], [alert("A")])) == ["page"] and len(sent) == 1


def test_undelivered_page_is_retried_without_judging_again(sent, monkeypatch):
    t = service(FakeProm())
    sent.fail = True
    r = t.process([alert("A")], [alert("A")])[0]
    assert r["delivery_error"] and sent == []
    sent.fail = False
    monkeypatch.setattr(t.cascade, "run", lambda *a, **k: pytest.fail("judged twice"))
    r = t.process([alert("A")], [alert("A")])[0]
    assert r["delivery_error"] is None and len(sent) == 1
    assert t.process([alert("A")], [alert("A")]) == []


def test_undelivered_page_does_not_mute_others(sent):
    t = service(FakeProm())
    a, b = alert("A"), alert("B")
    sent.fail = True
    t.process([a], [a])
    sent.fail = False
    assert kinds(t.process([b], [a, b])) == ["page"]


def test_repeated_alert_is_handled_once_until_it_resolves(sent):
    t, a = service(FakeProm()), alert("A")
    assert kinds(t.process([a], [a])) == ["page"]
    assert t.process([a], [a]) == []           # Alertmanager repeat_interval
    t.resolve([a])
    assert kinds(t.process([a], [a])) == ["page"]


def test_new_startsat_is_a_new_firing_even_without_a_resolved_message(sent):
    t, a = service(FakeProm()), alert("A")
    t.process([a | {"startsAt": "2026-01-01T00:00:00Z"}], [a])
    assert t.process([a | {"startsAt": "2026-01-01T00:00:00Z"}], [a]) == []
    assert kinds(t.process([a | {"startsAt": "2026-01-01T05:00:00Z"}], [a])) == ["page"]


def test_same_alertname_on_another_service_does_not_mute(sent):
    t = service(FakeProm())
    a, b, down = alert("HighErr", "a"), alert("HighErr", "b"), alert("Down", "a")
    t.process([a], [a])
    # HighErr on service a has resolved; only b's is still firing.
    assert kinds(t.process([down], [down, b])) == ["page"]
    # While a's own alert still fires, it is the same incident.
    t2 = service(FakeProm())
    t2.process([a], [a])
    assert kinds(t2.process([down], [down, a, b])) == ["mute"]


def test_second_service_paging_does_not_forget_the_first(sent):
    t = service(FakeProm())
    a, b, slow = alert("HighErr", "a"), alert("HighErr", "b"), alert("Slow", "a")
    t.process([a, b], [a, b])
    assert kinds(t.process([slow], [a, b, slow])) == ["mute"]


def test_alerts_without_a_service_label_never_mute_each_other(sent):
    t = service(FakeProm())
    a, b = alert("NodeDown", ""), alert("EtcdDown", "")
    t.process([a], [a])
    assert kinds(t.process([b], [a, b])) == ["page"]


def test_watch_survives_prometheus_outage_and_says_so_once(sent, capsys):
    prom = FakeProm(down=True)
    t = service(prom)
    s = w.Watcher(t, prom)
    for _ in range(w.BLIND_AFTER + 3):
        s.poll()
    assert len(sent) == 1 and "not being watched" in sent[0]
    prom.down, prom.firing = False, [alert("A")]
    s.poll()
    s.poll()
    assert len(sent) == 2 and "A on shop" in sent[1]


def test_watch_pages_again_after_an_alert_went_away(sent):
    prom = FakeProm([alert("A")])
    s = w.Watcher(service(prom), prom)
    s.poll()
    prom.firing = []
    s.poll()
    prom.firing = [alert("A")]
    s.poll()
    assert len(sent) == 2


@pytest.fixture
def server(tmp_path):
    started = []

    def start(prom):
        srv = w.make_server(service(prom, tmp_path), prom, 0, host="127.0.0.1")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        started.append(srv)

        def post(body):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/", data=data)
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as e:
                return e.code, None
        return post

    yield start
    for srv in started:
        srv.shutdown()
        srv.server_close()


def am(*alerts, status="firing"):
    return {"alerts": [{"status": status, "labels": a["labels"], "annotations": {}, "startsAt": "t0"} for a in alerts]}


def test_webhook_pages_once_over_real_http(server, sent):
    a = alert("A")
    post = server(FakeProm([a]))
    code, routes = post(am(a))
    assert code == 200 and [r["kind"] for r in routes] == ["page"] and len(sent) == 1
    assert post(am(a)) == (200, []) and len(sent) == 1


def test_webhook_mutes_across_alertmanager_groups(server, sent):
    # Alertmanager sends each group separately; whether the first alert still fires comes from Prometheus.
    # Its copy may carry external labels that Prometheus' own list lacks.
    a, b = alert("A"), alert("B")
    post = server(FakeProm([a, b]))
    post(am(alert("A", cluster="home")))
    assert [r["kind"] for r in post(am(alert("B", cluster="home")))[1]] == ["mute"]


def test_webhook_works_with_prometheus_down(server, sent):
    code, routes = server(FakeProm(down=True))(am(alert("A")))
    assert code == 200 and routes[0]["kind"] == "page" and len(sent) == 1


def test_webhook_asks_alertmanager_to_retry_when_the_page_was_not_delivered(server, sent):
    a = alert("A")
    post = server(FakeProm([a]))
    sent.fail = True
    assert post(am(a))[0] == 503
    sent.fail = False
    assert post(am(a))[0] == 200 and len(sent) == 1


def test_webhook_rejects_garbage(server, sent):
    assert server(FakeProm())(b"not json")[0] == 400
