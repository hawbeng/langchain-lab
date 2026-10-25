"""Rancher Manager tools: fleet-wide AI ops from Rancher's management ("local") cluster.

Rancher keeps the state of every downstream cluster as Kubernetes resources in its local
cluster (management.cattle.io, provisioning.cattle.io, fleet.cattle.io). These tools read
those resources with a least-privilege ServiceAccount (k8s/rancher/10-rbac.yaml): no Rancher
user token, no secrets. The one write tool (fleet_force_redeploy) is approval-gated by the graph.

Enable with TOOLSETS=rancher. Set K8S_MOCK=1 to run without a cluster.
"""
import datetime as dt
import os
import re

from langchain_core.tools import tool

from app.k8s_tools import _SECRET_RE

MOCK = os.environ.get("K8S_MOCK") == "1"
SYSTEM_NAMESPACES = ["cattle-system", "cattle-fleet-system", "cattle-fleet-local-system"]
# Fleet agents check in about every 15 min; stale = missed two check-ins (avoids flapping).
STALE_AFTER = dt.timedelta(minutes=35)
LOG_LINE_CHARS = 200  # per distinct log message sent to the model
# Controllers the agent may propose to restart (RBAC resourceNames match). Never rancher itself.
RESTARTABLE = {"cattle-system": {"rancher-webhook", "system-upgrade-controller"},
               "cattle-fleet-system": {"fleet-controller", "gitjob", "helmops"}}
_LOG_TS = re.compile(r"(\d{4}/\d\d/\d\d \d\d:\d\d:\d\d)\s*")  # Rancher log line prefix
MGMT, PROV, FLEET = ("management.cattle.io", "v3"), ("provisioning.cattle.io", "v1"), ("fleet.cattle.io", "v1alpha1")
_api = {}


def _clients():
    if not _api:
        from kubernetes import client, config

        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        _api["core"], _api["crd"] = client.CoreV1Api(), client.CustomObjectsApi()
    return _api["core"], _api["crd"]


def _list(gv, plural, namespace=None):
    _, crd = _clients()
    if namespace:
        return crd.list_namespaced_custom_object(*gv, namespace, plural)["items"]
    return crd.list_cluster_custom_object(*gv, plural)["items"]


def _ts(ts):
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else None


def _ago(ts):
    t = _ts(ts)
    if not t:
        return "never"
    s = int((dt.datetime.now(dt.timezone.utc) - t).total_seconds())
    return f"{s}s ago" if s < 120 else f"{s // 60}m ago" if s < 7200 else f"{s // 3600}h ago" if s < 172800 else f"{s // 86400}d ago"


def _stale(ts):
    t = _ts(ts)
    return t is None or dt.datetime.now(dt.timezone.utc) - t > STALE_AFTER


def _cond(obj, ctype):
    return next((c for c in obj.get("status", {}).get("conditions", []) or [] if c.get("type") == ctype), {})


def _gi(q):
    """Kubernetes memory quantity -> 'N.NGi' (best effort)."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(Ki|Mi|Gi|Ti)?", str(q or ""))
    if not m:
        return str(q or "?")
    v = float(m.group(1)) / {"Ki": 2**20, "Mi": 2**10, "Gi": 1, "Ti": 1 / 2**10, None: 2**30}[m.group(2)]
    return f"{v:.1f}Gi"


def _name(c):
    return c.get("spec", {}).get("displayName") or c["metadata"]["name"]


def _find_cluster(cluster):
    for c in _list(MGMT, "clusters"):
        if cluster in (c["metadata"]["name"], _name(c)):
            return c
    raise ValueError(f"no Rancher-managed cluster with name or id '{cluster}' - call list_managed_clusters")


def _fleet_last_seen():
    """mgmt cluster id -> Fleet agent lastSeen. Fleet clusters share name/namespace with provisioning clusters."""
    fleet = {(f["metadata"]["namespace"], f["metadata"]["name"]): f for f in _list(FLEET, "clusters")}
    out = {}
    for p in _list(PROV, "clusters"):
        f = fleet.get((p["metadata"]["namespace"], p["metadata"]["name"]))
        if f and p.get("status", {}).get("clusterName"):
            out[p["status"]["clusterName"]] = f.get("status", {}).get("agent", {}).get("lastSeen")
    return out


@tool
def list_managed_clusters() -> str:
    """List every cluster managed by Rancher with display name, ID, provider, Kubernetes version,
    Ready/Connected state, node count, CPU/memory requested vs allocatable, and when its Fleet agent
    last checked in. Start here for any fleet-wide or 'which clusters are unhealthy' question."""
    if MOCK:
        return ("harvester-01 (id c-j45lr) provider=harvester READY connected=True nodes=3 fleet_agent_last_seen=1m ago\n"
                "harvester-02 (id c-wrv5l) provider=harvester NOT READY (Disconnected: Cluster agent is not connected, "
                "since 3d ago) connected=False nodes=3 fleet_agent_last_seen=3d ago")
    seen = _fleet_last_seen()
    lines = []
    for c in sorted(_list(MGMT, "clusters"), key=_name):
        s, cid = c.get("status", {}), c["metadata"]["name"]
        ready, conn = _cond(c, "Ready"), _cond(c, "Connected")
        state = "READY" if ready.get("status") == "True" else (
            f"NOT READY ({ready.get('reason') or 'unknown'}: {ready.get('message') or 'no message'}, "
            f"since {_ago(ready.get('lastUpdateTime'))})")
        lines.append(
            f"{_name(c)} (id {cid}) provider={s.get('provider', '?')} k8s={s.get('version', {}).get('gitVersion', '?')} "
            f"{state} connected={conn.get('status', '?')} nodes={s.get('nodeCount', '?')} "
            f"cpu={s.get('requested', {}).get('cpu', '?')}/{s.get('allocatable', {}).get('cpu', '?')} "
            f"mem={_gi(s.get('requested', {}).get('memory'))}/{_gi(s.get('allocatable', {}).get('memory'))} "
            f"fleet_agent_last_seen={_ago(seen.get(cid))}")
    return "\n".join(lines) or "no managed clusters"


@tool
def get_cluster_details(cluster: str) -> str:
    """Deep-dive one Rancher-managed cluster (by display name or ID): every condition that is not
    healthy with reason, message and when it changed, provisioning status, agent image, creation
    time, and Fleet agent check-in. Use this to explain WHY a cluster is unhealthy or disconnected."""
    if MOCK:
        return ("harvester-02 (id c-wrv5l) provider=harvester created 3d ago\n"
                "Ready=False reason=Disconnected msg='Cluster agent is not connected' changed 3d ago\n"
                "fleet agent last seen 3d ago (STALE)")
    c = _find_cluster(cluster)
    s, cid = c.get("status", {}), c["metadata"]["name"]
    out = [f"{_name(c)} (id {cid}) provider={s.get('provider', '?')} driver={s.get('driver', '?')} "
           f"k8s={s.get('version', {}).get('gitVersion', '?')} created {_ago(c['metadata'].get('creationTimestamp'))} "
           f"agent_image={s.get('agentImage', '?')}"]
    conds = s.get("conditions", []) or []
    bad = [x for x in conds if x.get("status") != "True"]
    out.append(f"management conditions: {len(conds) - len(bad)} healthy, {len(bad)} not:")
    for x in bad:
        out.append(f"  {x.get('type')}={x.get('status')} reason={x.get('reason') or '-'} "
                   f"msg='{(x.get('message') or '')[:200]}' changed {_ago(x.get('lastUpdateTime') or x.get('lastTransitionTime'))}")
    for p in _list(PROV, "clusters"):
        if p.get("status", {}).get("clusterName") == cid:
            pbad = [x for x in p["status"].get("conditions", []) or [] if x.get("status") not in ("True", None)
                    and x.get("type") not in ("Reconciling", "Stalled")]
            out.append(f"provisioning cluster {p['metadata']['namespace']}/{p['metadata']['name']}: "
                       f"ready={p['status'].get('ready')} " + ("; ".join(
                           f"{x['type']}={x['status']} {(x.get('message') or '')[:120]}" for x in pbad) or "no failing conditions"))
    last = _fleet_last_seen().get(cid)
    out.append(f"fleet agent last seen {_ago(last)}" + (" (STALE: Fleet status for this cluster is not current)" if _stale(last) else ""))
    if _cond(c, "Connected").get("status") != "True":
        out.append("NOTE: cluster is disconnected; node and workload data in Rancher is last-known state, not live.")
    return "\n".join(out)


@tool
def list_cluster_nodes(cluster: str) -> str:
    """List the nodes of a Rancher-managed cluster (by display name or ID) as Rancher last saw them:
    hostname, roles, Ready state, IP, kubelet version, and any pressure/unschedulable problems."""
    if MOCK:
        return "server01 roles=controlplane,etcd,worker Ready=True ip=172.21.0.2 kubelet=v1.36.4+rke2r1"
    c = _find_cluster(cluster)
    lines = []
    for n in _list(MGMT, "nodes", namespace=c["metadata"]["name"]):
        spec, ist = n.get("spec", {}), n.get("status", {}).get("internalNodeStatus", {}) or {}
        roles = ",".join(r for r, on in (("controlplane", spec.get("controlPlane")), ("etcd", spec.get("etcd")),
                                          ("worker", spec.get("worker"))) if on) or "none"
        conds = {x["type"]: x["status"] for x in ist.get("conditions", []) or []}
        problems = [t for t, v in conds.items() if t != "Ready" and v == "True"]
        if spec.get("unschedulable"):
            problems.append("Unschedulable")
        addr = next((a["address"] for a in ist.get("addresses", []) or [] if a.get("type") == "InternalIP"), "?")
        lines.append(f"{n.get('status', {}).get('nodeName') or spec.get('requestedHostname')} roles={roles} "
                     f"Ready={conds.get('Ready', '?')} ip={addr} kubelet={ist.get('nodeInfo', {}).get('kubeletVersion', '?')}"
                     + (f" PROBLEMS={','.join(problems)}" if problems else ""))
    note = "" if _cond(c, "Connected").get("status") == "True" else "\n(last-known state: cluster is disconnected)"
    return ("\n".join(lines) or f"no nodes recorded for {_name(c)}") + note


@tool
def get_fleet_status() -> str:
    """Fleet (GitOps) health across all clusters: each GitRepo with repo, branch, commit, ready
    deployments and failing conditions; bundles that are not fully ready; and each cluster's Fleet
    agent check-in, flagging STALE agents whose reported bundle status can no longer be trusted."""
    if MOCK:
        return ("gitrepo fleet-local/fleet-examples repo=https://github.com/x/y.git@main ready=1/1\n"
                "cluster fleet-default/c-wrv5l bundles=1/1 agent last seen 3d ago STALE")
    out, healthy_clusters = [], 0
    for g in _list(FLEET, "gitrepos"):
        s, sp = g.get("status", {}), g.get("spec", {})
        bad = [x for x in s.get("conditions", []) or []
               if (x.get("type") in ("Ready", "Accepted", "GitPolling") and x.get("status") != "True")
               or (x.get("type") == "Stalled" and x.get("status") == "True")]
        ref = f"gitrepo {g['metadata']['namespace']}/{g['metadata']['name']}"
        ready, commit = s.get("display", {}).get("readyBundleDeployments", "?"), (s.get("commit") or "?")[:8]
        if not bad:  # healthy: one short line; repo/paths only matter when something is wrong
            out.append(f"{ref} ready={ready} commit={commit}")
            continue
        out.append(f"{ref} repo={sp.get('repo')}@{sp.get('branch', '?')} paths={sp.get('paths')} commit={commit} "
                   f"ready={ready} forceSyncGeneration={sp.get('forceSyncGeneration', 0)}"
                   + "".join(f"\n  {x['type']}={x['status']} {(x.get('message') or '')[:200]}" for x in bad))
    for b in _list(FLEET, "bundles"):
        rc = b.get("status", {}).get("display", {}).get("readyClusters", "")
        if "/" in rc and rc.split("/")[0] != rc.split("/")[1]:
            msg = next((x.get("message") for x in b["status"].get("conditions", []) or [] if x.get("status") != "True"), "")
            out.append(f"bundle NOT READY {b['metadata']['namespace']}/{b['metadata']['name']} ready={rc} {(msg or '')[:200]}")
    for f in _list(FLEET, "clusters"):
        last = f.get("status", {}).get("agent", {}).get("lastSeen")
        rb = f.get("status", {}).get("display", {}).get("readyBundles", "?")
        if not _stale(last) and "/" in rb and rb.split("/")[0] == rb.split("/")[1]:
            healthy_clusters += 1  # only problem clusters are listed one by one
            continue
        out.append(f"cluster {f['metadata']['namespace']}/{f['metadata']['name']} bundles_ready={rb} "
                   f"agent last seen {_ago(last)}" + (" STALE (reported status may be out of date)" if _stale(last) else ""))
    if healthy_clusters:
        out.append(f"{healthy_clusters} other Fleet clusters healthy (all bundles ready, agent checking in)")
    return "\n".join(out) or "no Fleet resources found"


@tool
def rancher_system_health() -> str:
    """Health of Rancher Manager itself: Rancher server version and the pods of Rancher, its webhook
    and Fleet controllers (phase, readiness, restart counts, and why/when containers last restarted)."""
    if MOCK:
        return "rancher v2.15.1\ncattle-system/rancher-abc Running ready=1/1 restarts=17 last_restart=Error 2d ago"
    core, crd = _clients()
    try:
        ver = crd.get_cluster_custom_object(*MGMT, "settings", "server-version").get("value", "?")
    except Exception as e:  # noqa: BLE001 - report instead of failing the whole check
        ver = f"unknown ({type(e).__name__})"
    lines = [f"rancher server-version {ver}"]
    for ns in SYSTEM_NAMESPACES:
        try:
            pods = core.list_namespaced_pod(ns).items
        except Exception as e:  # noqa: BLE001
            lines.append(f"{ns}: cannot list pods ({type(e).__name__})")
            continue
        for p in pods:
            cs = p.status.container_statuses or []
            restarts = sum(x.restart_count for x in cs)
            last = [x.last_state.terminated for x in cs if x.last_state and x.last_state.terminated]
            why = (f" last_restart={last[0].reason} exit={last[0].exit_code} {_ago(last[0].finished_at.isoformat())}"
                   if last and last[0].finished_at else "")
            lines.append(f"{ns}/{p.metadata.name} {p.status.phase} ready={sum(x.ready for x in cs)}/{len(cs)} "
                         f"restarts={restarts}{why}")
    return "\n".join(lines)


@tool
def search_rancher_logs(pattern: str, minutes: int = 60, max_lines: int = 15) -> str:
    """Search recent Rancher server logs (all rancher pods in cattle-system) for lines containing
    `pattern` (case-insensitive), e.g. a cluster ID like c-wrv5l, 'error', or 'websocket'. Use it to
    find evidence for disconnects or errors. Secret-looking values are redacted."""
    if MOCK:
        return "rancher-abc: [ERROR] error in remotedialer server: cluster c-wrv5l agent disconnected"
    core, _ = _clients()
    minutes, max_lines = max(1, min(int(minutes), 1440)), max(1, min(int(max_lines), 50))
    rx = re.compile(re.escape(pattern), re.I)
    hits = []
    for p in core.list_namespaced_pod("cattle-system", label_selector="app=rancher").items:
        try:
            # raw bytes: the client repr()s non-UTF-8 log content instead of returning text
            text = core.read_namespaced_pod_log(p.metadata.name, "cattle-system", container="rancher",
                                                since_seconds=minutes * 60, tail_lines=20000,
                                                _preload_content=False).data.decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            hits.append(f"{p.metadata.name}: cannot read logs ({type(e).__name__})")
            continue
        hits += [ln.strip() for ln in text.splitlines() if rx.search(ln)]
    if not hits:
        return f"no rancher log lines matching '{pattern}' in the last {minutes}m"
    # Controllers repeat the same error every few seconds: collapse repeats to count + first/last time.
    groups = {}
    for ln in hits:
        m = _LOG_TS.match(ln)
        ts, msg = (m.group(1), ln[m.end():]) if m else ("", ln)
        g = groups.setdefault(msg[:LOG_LINE_CHARS], [0, ts, ts])  # lines from several pods interleave: keep min/max
        g[0] += 1
        g[1], g[2] = (min(g[1], ts) if g[1] else ts) if ts else g[1], max(g[2], ts)
    rows = sorted(groups.items(), key=lambda kv: kv[1][2])[-max_lines:]  # most recently seen last
    body = "\n".join(f"x{n} [{first} .. {last}] {msg}" if n > 1 else f"[{last}] {msg}" for msg, (n, first, last) in rows)
    return _SECRET_RE.sub(r"\1\2<redacted>",
                          f"{len(hits)} matching lines, {len(groups)} distinct messages (showing {len(rows)}):\n{body}")


@tool
def fleet_force_redeploy(gitrepo: str, namespace: str) -> str:
    """Force Fleet to re-sync and redeploy a GitRepo (increments spec.forceSyncGeneration).
    WRITE action: requires human approval. Namespace is fleet-local or fleet-default (see get_fleet_status)."""
    if MOCK:
        return f"gitrepo {namespace}/{gitrepo} forceSyncGeneration 4 -> 5"
    _, crd = _clients()
    g = crd.get_namespaced_custom_object(*FLEET, namespace, "gitrepos", gitrepo)
    gen = int(g.get("spec", {}).get("forceSyncGeneration") or 0)
    crd.patch_namespaced_custom_object(*FLEET, namespace, "gitrepos", gitrepo,
                                       {"spec": {"forceSyncGeneration": gen + 1}})
    return f"gitrepo {namespace}/{gitrepo} forceSyncGeneration {gen} -> {gen + 1}; Fleet will re-sync and redeploy its bundles"


@tool
def restart_rancher_component(namespace: str, deployment: str) -> str:
    """Rollout-restart a Rancher/Fleet controller Deployment on the management cluster. WRITE action:
    requires human approval. Allowed: cattle-system/{rancher-webhook, system-upgrade-controller},
    cattle-fleet-system/{fleet-controller, gitjob, helmops}. The Rancher server itself is never restarted."""
    if deployment not in RESTARTABLE.get(namespace, set()):
        raise ValueError(f"{namespace}/{deployment} is not restartable by the agent; allowed: {RESTARTABLE}")
    if MOCK:
        return f"{namespace}/{deployment} restarted"
    from kubernetes import client

    _clients()
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    client.AppsV1Api().patch_namespaced_deployment(deployment, namespace, {"spec": {"template": {"metadata": {
        "annotations": {"kubectl.kubernetes.io/restartedAt": now}}}}})
    return f"{namespace}/{deployment} rollout restart at {now}"


READ_TOOLS = [list_managed_clusters, get_cluster_details, list_cluster_nodes, get_fleet_status,
              rancher_system_health, search_rancher_logs]
WRITE_TOOLS = [fleet_force_redeploy, restart_rancher_component]
ALL_TOOLS = READ_TOOLS + WRITE_TOOLS
