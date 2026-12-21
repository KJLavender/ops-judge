"""Turn the judges' answers into one of three routes: page now, list as not urgent (digest), or mute."""

from __future__ import annotations

from dataclasses import dataclass

from judge_core.cascade import Decision


@dataclass
class Route:
    kind: str     # page | digest | mute
    reason: str


def route(page: Decision, severity: Decision | None, ongoing_page: str | None = None) -> Route:
    """`ongoing_page` names an alert on the same service that already paged and is STILL firing: that is the
    same incident, so don't wake anyone twice. A fixed time window is wrong here; it swallows a second,
    unrelated incident that starts soon after the first one ended."""
    sev = severity.decision if severity and severity.status == "decided" else None
    if page.decision is True:
        if ongoing_page:
            return Route("mute", f"same incident as {ongoing_page}, which already paged and is still firing")
        why = "decided by " + (page.decided_by or page.status) + ("" if page.status == "decided" else " (fail closed)")
        return Route("page", why + (f", severity {sev}" if sev is not None else ""))
    return Route("digest", "no user impact" + (f", severity {sev}" if sev is not None else ""))


def ongoing(paged: list[dict], labels: dict, firing: list[dict]) -> str | None:
    """Name of another alert on the same service that already paged and is still firing, if any.

    `paged` holds the label sets of alerts that paged, `labels` is the new alert's, `firing` the alerts firing
    now. The very alert that paged must still fire: the same alertname on another service proves nothing.
    Alertmanager may add external labels that Prometheus' own list lacks, hence subset rather than equality.
    Without a service label there is no telling what belongs together, so nothing is muted."""
    if not labels.get("service"):
        return None
    for p in paged:
        same_service = all(p.get(k) == labels.get(k) for k in ("namespace", "service"))
        if same_service and p.get("alertname") != labels.get("alertname") and any(
                f["labels"].get("alertname") == p.get("alertname") and f["labels"].items() <= p.items() for f in firing):
            return p["alertname"]
    return None
