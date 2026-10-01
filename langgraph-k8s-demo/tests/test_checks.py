"""Detector regressions, with a fake Kubernetes API (no cluster)."""
import datetime as dt
from types import SimpleNamespace as NS

from app import checks


def _pod(name, phase, ready, app=None, restarted_minutes_ago=None):
    term = None
    if restarted_minutes_ago is not None:
        term = NS(reason="Error", exit_code=1,
                  finished_at=dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=restarted_minutes_ago))
    cs = [NS(ready=ready, restart_count=1 if term else 0, last_state=NS(terminated=term))]
    return NS(metadata=NS(name=name, labels={"app": app} if app else {}), status=NS(phase=phase, container_statuses=cs))


def _run(monkeypatch, pods):
    core = NS(list_namespaced_pod=lambda ns: NS(items=pods if ns == "cattle-system" else []))
    monkeypatch.setattr(checks, "_clients", lambda: (core, None))
    return {f["kind"] + ":" + f["fingerprint"].split("/")[-1] for f in checks._system_pod_findings()}


def test_completed_helm_operation_job_is_not_unhealthy(monkeypatch):
    # Rancher helm-operation pods end in phase Succeeded with containers not ready: healthy, not an incident.
    assert _run(monkeypatch, [_pod("helm-operation-k8wx6", "Succeeded", ready=False)]) == set()


def test_unready_running_pod_is_unhealthy(monkeypatch):
    assert _run(monkeypatch, [_pod("rancher-abc-1", "Running", ready=False, app="rancher")]) == \
        {"system_pod_unhealthy:rancher"}


def test_recent_restart_is_reported_and_old_one_is_not(monkeypatch):
    assert _run(monkeypatch, [_pod("rancher-webhook-x-1", "Running", True, "rancher-webhook", 5)]) == \
        {"system_pod_restarting:rancher-webhook"}
    assert _run(monkeypatch, [_pod("rancher-webhook-x-1", "Running", True, "rancher-webhook", 120)]) == set()
