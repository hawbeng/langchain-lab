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


def _fleet(monkeypatch, bundles, gitrepo_conditions):
    data = {"clusters": [], "gitrepos": [{"metadata": {"namespace": "fleet-default", "name": "langchain-lab-demo"},
                                          "status": {"conditions": gitrepo_conditions}}],
            "bundles": bundles}
    monkeypatch.setattr(checks, "_list", lambda gv, plural, namespace=None: data.get(plural, []))
    monkeypatch.setattr(checks, "_fleet_last_seen", lambda: {})
    monkeypatch.setattr(checks, "_system_pod_findings", lambda: [])
    return sorted(f["kind"] for f in checks.rancher_findings()[0])


def _bundle(name, ready, expected=False):
    labels = {"fleet.cattle.io/repo-name": "langchain-lab-demo"}
    if expected:
        labels[checks.EXPECTED_UNHEALTHY] = "true"
    return {"metadata": {"namespace": "fleet-default", "name": name, "labels": labels},
            "status": {"display": {"readyClusters": ready}}}


NOT_READY = [{"type": "Ready", "status": "False"}, {"type": "Stalled", "status": "False"}]


def test_expected_unhealthy_bundle_raises_nothing(monkeypatch):
    bundles = [_bundle("langchain-lab-demo-fleet-demo", "1/1"),
               _bundle("langchain-lab-demo-fleet-demo-faults", "0/1", expected=True)]
    assert _fleet(monkeypatch, bundles, NOT_READY) == []


def test_real_unready_bundle_still_reported(monkeypatch):
    bundles = [_bundle("langchain-lab-demo-fleet-demo", "0/1"),
               _bundle("langchain-lab-demo-fleet-demo-faults", "0/1", expected=True)]
    assert _fleet(monkeypatch, bundles, NOT_READY) == ["bundle_not_ready", "gitrepo_failing"]


def test_stalled_gitrepo_always_reported(monkeypatch):
    stalled = [{"type": "Ready", "status": "True"}, {"type": "Stalled", "status": "True", "message": "dial tcp :22"}]
    assert _fleet(monkeypatch, [], stalled) == ["gitrepo_failing"]


def _downstream(monkeypatch, pods=None, error=None):
    def problem_pods(_cid):
        if error:
            raise error
        return pods
    monkeypatch.setattr(checks.ds, "configured", lambda: True)
    monkeypatch.setattr(checks.ds, "problem_pods", problem_pods)
    return [f["evidence"]["owner"] for f in checks.downstream_findings({"c-1": "harvester-01"})]


def _bad(owner, expected=False):
    return {"namespace": "demo", "pod": owner.lower() + "-x", "owner": owner, "reason": "CrashLoopBackOff",
            "restarts": 9, "expected": expected}


def test_expected_unhealthy_pods_open_no_incident(monkeypatch):
    # payments-api is broken on purpose (pod label aiops.lab/expected-unhealthy): it flapped into 429 incidents
    pods = [_bad("Deployment/payments-api", expected=True), _bad("Deployment/web")]
    assert _downstream(monkeypatch, pods) == ["Deployment/web"]


def test_unreadable_cluster_is_logged_once(monkeypatch, caplog):
    checks._scan_failures.clear()
    forbidden = Exception("Forbidden")
    forbidden.status = 403
    for _ in range(3):
        assert _downstream(monkeypatch, error=forbidden) == []
    warnings = [r for r in caplog.records if "downstream scan" in r.getMessage()]
    assert len(warnings) == 1 and "not bound" in warnings[0].getMessage()
    assert _downstream(monkeypatch, pods=[]) == [] and "c-1" not in checks._scan_failures


def _stalled(message, minutes_ago):
    t = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [{"type": "Ready", "status": "True"},
            {"type": "Stalled", "status": "True", "message": message, "lastTransitionTime": t}]


DNS = "dial tcp: lookup ssh.github.com on 10.43.0.10:53: server misbehaving"


def test_fresh_network_stall_waits_for_fleets_own_retry(monkeypatch):
    assert _fleet(monkeypatch, [], _stalled(DNS, minutes_ago=3)) == []


def test_network_stall_that_persists_is_reported(monkeypatch):
    assert _fleet(monkeypatch, [], _stalled(DNS, minutes_ago=20)) == ["gitrepo_failing"]


def test_auth_error_is_reported_immediately(monkeypatch):
    auth = "ssh: handshake failed: ssh: unable to authenticate, attempted methods [none publickey]"
    assert _fleet(monkeypatch, [], _stalled(auth, minutes_ago=1)) == ["gitrepo_failing"]
