"""Deterministic detectors for the AI-ops monitor: cheap, no LLM, run every sweep.

Each returns findings: {fingerprint, kind, severity, cluster, title, evidence}. The fingerprint is
stable for "the same problem", so the store can dedupe across sweeps and auto-resolve when a
finding disappears. The LLM is only used afterwards, to triage NEW incidents.
"""
import datetime as dt
import logging
import os
import re

from app import downstream_tools as ds
from app.rancher_tools import FLEET, MGMT, SYSTEM_NAMESPACES, _clients, _cond, _fleet_last_seen, _list, _name, _stale

log = logging.getLogger("aiops.checks")
RESTART_WINDOW = dt.timedelta(minutes=15)
# A GitRepo stalled by a network/DNS error usually recovers on Fleet's next poll: only report it once the
# stall is older than this (auth, branch, path and other errors are reported immediately).
GIT_NETWORK_GRACE = dt.timedelta(minutes=int(os.environ.get("AIOPS_GIT_NETWORK_GRACE_MINUTES", "15")))
NETWORK_ERROR = re.compile(r"context deadline exceeded|i/o timeout|server misbehaving|no such host|"
                           r"connection (reset|refused|timed out)|TLS handshake timeout|unexpected packet|"
                           r"read tcp|dial tcp|EOF", re.I)
EXPECTED_UNHEALTHY = ds.EXPECTED_UNHEALTHY


def _f(fingerprint, kind, severity, title, cluster=None, **evidence):
    return {"fingerprint": fingerprint, "kind": kind, "severity": severity, "cluster": cluster,
            "title": title, "evidence": evidence}


def rancher_findings():
    out = []
    clusters = _list(MGMT, "clusters")
    seen = _fleet_last_seen()
    connected = {}  # id -> display name
    for c in clusters:
        cid, name = c["metadata"]["name"], _name(c)
        ready, conn = _cond(c, "Ready"), _cond(c, "Connected")
        if ready.get("status") != "True" or conn.get("status") != "True":
            out.append(_f(f"cluster_unhealthy:{cid}", "cluster_unhealthy", "critical",
                          f"{name} is not ready: {ready.get('reason') or 'unknown'} - {ready.get('message') or 'no message'}",
                          cluster=name, cluster_id=cid, ready=ready, connected=conn,
                          provider=c.get("status", {}).get("provider")))
            continue  # everything else about a down cluster is a symptom of this incident
        connected[cid] = name
        if cid in seen and _stale(seen[cid]):
            out.append(_f(f"fleet_agent_stale:{cid}", "fleet_agent_stale", "warning",
                          f"Fleet agent on {name} last checked in at {seen[cid]} (stale)",
                          cluster=name, cluster_id=cid, last_seen=seen[cid]))
        for n in _list(MGMT, "nodes", namespace=cid):
            conds = {x["type"]: x["status"] for x in
                     (n.get("status", {}).get("internalNodeStatus", {}) or {}).get("conditions", []) or []}
            if conds and conds.get("Ready") != "True":
                node = n.get("status", {}).get("nodeName") or n["metadata"]["name"]
                out.append(_f(f"node_not_ready:{cid}:{node}", "node_not_ready", "critical",
                              f"Node {node} on {name} is not Ready", cluster=name, cluster_id=cid, node=node,
                              conditions=conds))
    bundles = _list(FLEET, "bundles")
    unready = [b for b in bundles if _bundle_unready(b)]
    for g in _list(FLEET, "gitrepos"):
        conds = g.get("status", {}).get("conditions", []) or []
        stalled = [x for x in conds if x.get("type") == "Stalled" and x.get("status") == "True"]
        not_ready = [x for x in conds if x.get("type") == "Ready" and x.get("status") != "True"]
        if not_ready and not stalled and not any(
                b["metadata"]["namespace"] == g["metadata"]["namespace"]
                and (b["metadata"].get("labels") or {}).get("fleet.cattle.io/repo-name") == g["metadata"]["name"]
                and not _expected_unhealthy(b) for b in unready):
            not_ready = []  # only expected-unhealthy bundles are behind this GitRepo's NotReady
        if stalled and all(_young_network_error(x) for x in stalled):
            continue  # transient network stall: Fleet retries on its own; report it if it persists
        bad = stalled + not_ready
        if bad:
            ref = f"{g['metadata']['namespace']}/{g['metadata']['name']}"
            out.append(_f(f"gitrepo_failing:{ref}", "gitrepo_failing", "warning", f"Fleet GitRepo {ref} is not ready",
                          gitrepo=ref, conditions=bad))
    for b in unready:
        if _expected_unhealthy(b):
            continue
        rc = b["status"]["display"]["readyClusters"]
        ref = f"{b['metadata']['namespace']}/{b['metadata']['name']}"
        out.append(_f(f"bundle_not_ready:{ref}", "bundle_not_ready", "warning",
                      f"Fleet bundle {ref} ready on {rc} clusters", bundle=ref, ready=rc))
    out += _system_pod_findings()
    return out, connected


def _young_network_error(cond, now=None):
    """True for a condition caused by a network/DNS error that started less than GIT_NETWORK_GRACE ago."""
    if not NETWORK_ERROR.search(cond.get("message") or ""):
        return False
    since = cond.get("lastTransitionTime") or cond.get("lastUpdateTime")
    if not since:
        return False
    started = dt.datetime.fromisoformat(since.replace("Z", "+00:00"))
    return (now or dt.datetime.now(dt.timezone.utc)) - started < GIT_NETWORK_GRACE


def _bundle_unready(b):
    rc = (b.get("status") or {}).get("display", {}).get("readyClusters", "")
    return "/" in rc and rc.split("/")[0] != rc.split("/")[1]


def _expected_unhealthy(b):
    return (b["metadata"].get("labels") or {}).get(EXPECTED_UNHEALTHY) == "true"


def _system_pod_findings():
    core, _ = _clients()
    now = dt.datetime.now(dt.timezone.utc)
    out = []
    for ns in SYSTEM_NAMESPACES:
        for p in core.list_namespaced_pod(ns).items:
            if p.status.phase == "Succeeded":  # completed jobs (e.g. Rancher helm-operation-*) are healthy, not "unready"
                continue
            app = (p.metadata.labels or {}).get("app") or p.metadata.name.rsplit("-", 2)[0]
            cs = p.status.container_statuses or []
            if p.status.phase != "Running" or (cs and not all(x.ready for x in cs)):
                out.append(_f(f"system_pod_unhealthy:{ns}/{app}", "system_pod_unhealthy", "critical",
                              f"Rancher component {ns}/{app} is not healthy ({p.status.phase})",
                              cluster="local", pod=p.metadata.name, phase=p.status.phase))
                continue
            recent = [x.last_state.terminated for x in cs if x.last_state and x.last_state.terminated
                      and x.last_state.terminated.finished_at and now - x.last_state.terminated.finished_at < RESTART_WINDOW]
            if recent:
                t = recent[0]
                out.append(_f(f"system_pod_restarting:{ns}/{app}", "system_pod_restarting", "warning",
                              f"Rancher component {ns}/{app} restarted recently ({t.reason}, exit {t.exit_code})",
                              cluster="local", pod=p.metadata.name, reason=t.reason, exit_code=t.exit_code,
                              finished_at=t.finished_at.isoformat(),
                              restarts=sum(x.restart_count for x in cs)))
    return out


def downstream_findings(connected):
    """Problem pods inside each connected cluster (id -> name), grouped per owning workload."""
    if not ds.configured():
        return []
    out = []
    for cid, cname in sorted(connected.items()):
        try:
            pods = ds.problem_pods(cid)
        except Exception as e:  # noqa: BLE001 - one unreachable cluster must not stop the sweep
            _scan_failed(cid, cname, e)
            continue
        if _scan_failures.pop(cid, None):
            log.info("downstream scan of %s (%s) works again", cname, cid)
        by_owner = {}
        for p in pods:
            if p.get("expected"):  # broken on purpose (label EXPECTED_UNHEALTHY): not an incident
                continue
            by_owner.setdefault((p["namespace"], p["owner"]), []).append(p)
        for (ns, owner), ps in by_owner.items():
            out.append(_f(f"workload_unhealthy:{cid}:{ns}/{owner}", "workload_unhealthy", "warning",
                          f"{owner} in {ns} on {cname}: {ps[0]['reason']} ({len(ps)} pod(s), {ps[0]['restarts']} restarts)",
                          cluster=cname, cluster_id=cid, namespace=ns, owner=owner, pods=ps[:5]))
    return out


_scan_failures = {}  # cluster id -> last error text, so a cluster we cannot read is logged once, not every sweep


def _scan_failed(cid, cname, e):
    status = getattr(e, "status", None)
    msg = f"HTTP {status}" if status else f"{type(e).__name__}: {e}"
    if _scan_failures.get(cid) != msg:
        hint = " (aiops-responder is not bound to this cluster)" if status == 403 else ""
        log.warning("downstream scan of %s (%s) failed: %s%s; logged again only if the error changes",
                    cname, cid, msg, hint)
    _scan_failures[cid] = msg


def run_all():
    findings, connected = rancher_findings()
    return findings + downstream_findings(connected)
