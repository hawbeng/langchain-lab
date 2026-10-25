"""Downstream drill-down: inspect (and, with approval, restart) workloads INSIDE any cluster
Rancher manages, through Rancher's authenticating proxy /k8s/clusters/<cluster-id>.

Identity: a dedicated, restricted Rancher user's API token (RANCHER_TOKEN), bound per cluster
to the "AIOps Responder" role (k8s/rancher/20-roletemplate.yaml): read pods/logs/events/nodes/
workloads, patch workloads for rollout restarts, no secrets. Rancher enforces that role, so the
agent can only see and do what the user is bound to, cluster by cluster.

  RANCHER_URL      e.g. https://rancher.example.com
  RANCHER_TOKEN    token-xxxxx:yyyy for the restricted user (never an admin token)
  RANCHER_CA_PEM   PEM of Rancher's CA if it uses a private CA (optional)

Enable with TOOLSETS=...,downstream. Set K8S_MOCK=1 to run without a cluster.
"""
import datetime as dt
import os
import tempfile

from langchain_core.tools import tool

from app.k8s_tools import _SECRET_RE
from app.rancher_tools import _cond, _find_cluster, _name

MOCK = os.environ.get("K8S_MOCK") == "1"
RANCHER_URL = os.environ.get("RANCHER_URL", "").rstrip("/")
PROBLEM_REASONS = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError",
                   "CreateContainerError", "InvalidImageName", "RunContainerError"}
PENDING_AFTER = dt.timedelta(minutes=10)
# Label (on Fleet bundles and on pods) for things broken on purpose, e.g. the demo's payments-api: the monitor
# ignores them; the chat tools still report them.
EXPECTED_UNHEALTHY = "aiops.lab/expected-unhealthy"
_cache = {}


def configured():
    return bool(RANCHER_URL and os.environ.get("RANCHER_TOKEN"))


def _apis(cluster):
    """(core, apps, display name, cluster id) for a connected downstream cluster, via Rancher's proxy."""
    from kubernetes import client

    c = _find_cluster(cluster)
    cid, name = c["metadata"]["name"], _name(c)
    if _cond(c, "Connected").get("status") != "True":
        raise RuntimeError(f"{name} ({cid}) is disconnected - Rancher cannot proxy to it; use get_cluster_details")
    if cid not in _cache:
        cfg = client.Configuration()
        cfg.host = f"{RANCHER_URL}/k8s/clusters/{cid}"
        cfg.api_key = {"authorization": f"Bearer {os.environ['RANCHER_TOKEN']}"}
        pem = os.environ.get("RANCHER_CA_PEM", "").strip()
        if pem:
            f = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False)
            f.write(pem + "\n")
            f.close()
            cfg.ssl_ca_cert = f.name
        api = client.ApiClient(cfg)
        _cache[cid] = (client.CoreV1Api(api), client.AppsV1Api(api))
    return (*_cache[cid], name, cid)


def _owner(p):
    """Workload that owns a pod: Deployment name for ReplicaSet-owned pods, else the owner's name."""
    refs = p.metadata.owner_references or []
    if not refs:
        return f"Pod/{p.metadata.name}"
    kind, name = refs[0].kind, refs[0].name
    h = (p.metadata.labels or {}).get("pod-template-hash")
    if kind == "ReplicaSet" and h and name.endswith("-" + h):
        return f"Deployment/{name[: -len(h) - 1]}"
    return f"{kind}/{name}"


def problem_pods(cluster):
    """Structured list of unhealthy pods in one downstream cluster (used by tools and the monitor)."""
    core, _, _, _ = _apis(cluster)
    now = dt.datetime.now(dt.timezone.utc)
    out = []
    for p in core.list_pod_for_all_namespaces().items:
        cs = p.status.container_statuses or []
        reason = next((s.state.waiting.reason for s in cs if s.state and s.state.waiting
                       and s.state.waiting.reason in PROBLEM_REASONS), None)
        started = p.status.start_time or p.metadata.creation_timestamp
        if not reason and p.status.phase == "Pending" and started and now - started > PENDING_AFTER:
            reason = "Pending>10m"
        if reason:
            out.append({"namespace": p.metadata.namespace, "pod": p.metadata.name, "owner": _owner(p),
                        "reason": reason, "restarts": sum(s.restart_count for s in cs),
                        "expected": (p.metadata.labels or {}).get(EXPECTED_UNHEALTHY) == "true"})
    return out


@tool
def downstream_find_problem_pods(cluster: str) -> str:
    """Scan ALL namespaces of a downstream cluster (display name or ID) for unhealthy pods:
    CrashLoopBackOff, image pull errors, config errors, or Pending over 10 minutes."""
    if MOCK:
        return "demo/payments-api-6c6c8 owner=Deployment/payments-api reason=CrashLoopBackOff restarts=36"
    pods = problem_pods(cluster)
    if not pods:
        return f"no problem pods in {cluster}"
    return "\n".join(f"{p['namespace']}/{p['pod']} owner={p['owner']} reason={p['reason']} restarts={p['restarts']}"
                     for p in pods[:50]) + (f"\n... {len(pods) - 50} more" if len(pods) > 50 else "")


@tool
def downstream_list_pods(cluster: str, namespace: str) -> str:
    """List pods in one namespace of a downstream cluster with phase/reason, restarts and owner."""
    if MOCK:
        return "payments-api-6c6c8 CrashLoopBackOff restarts=36 owner=Deployment/payments-api"
    core, _, _, _ = _apis(cluster)
    lines = []
    for p in core.list_namespaced_pod(namespace).items:
        cs = p.status.container_statuses or []
        reason = next((s.state.waiting.reason for s in cs if s.state and s.state.waiting), None)
        lines.append(f"{p.metadata.name} {reason or p.status.phase} restarts={sum(s.restart_count for s in cs)} "
                     f"owner={_owner(p)}")
    return "\n".join(lines) or f"no pods in {namespace}"


@tool
def downstream_get_warning_events(cluster: str, namespace: str) -> str:
    """Recent Warning events in one namespace of a downstream cluster."""
    if MOCK:
        return "BackOff Pod/payments-api-6c6c8: Back-off restarting failed container"
    core, _, _, _ = _apis(cluster)
    evs = [e for e in core.list_namespaced_event(namespace).items if e.type == "Warning"]
    evs.sort(key=lambda e: e.last_timestamp or e.event_time or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    return "\n".join(f"{e.reason} {e.involved_object.kind}/{e.involved_object.name}: {e.message}"
                     for e in evs[-15:]) or f"no warning events in {namespace}"


@tool
def downstream_get_pod_logs(cluster: str, namespace: str, pod: str, tail_lines: int = 50) -> str:
    """Logs of a pod in a downstream cluster; for a crash-looping pod, the last crashed container's
    logs come first (usually the root cause). Secret-looking values are redacted."""
    if MOCK:
        return "[previous container] FATAL: DB_PASSWORD not set"
    from kubernetes.client.rest import ApiException

    core, _, _, _ = _apis(cluster)
    tail_lines = max(1, min(int(tail_lines), 200))
    out = []
    for previous in (True, False):
        try:
            text = core.read_namespaced_pod_log(pod, namespace, tail_lines=tail_lines, previous=previous,
                                                _preload_content=False).data.decode("utf-8", "replace")
        except ApiException as e:
            if e.status == 403:
                raise
            continue
        if text.strip():
            out.append(f"[{'previous' if previous else 'current'} container]\n{text.strip()}")
    return _SECRET_RE.sub(r"\1\2<redacted>", "\n".join(out) or f"no logs for {namespace}/{pod}")[-4000:]


@tool
def downstream_rollout_restart(cluster: str, namespace: str, kind: str, name: str) -> str:
    """Rollout-restart a Deployment, StatefulSet or DaemonSet in a downstream cluster.
    WRITE action: requires human approval; platform namespaces are refused by policy.
    Only useful for transient failures - it does not fix configuration errors."""
    if MOCK:
        return f"{kind}/{name} in {namespace} on {cluster} restarted"
    _, apps, cname, _ = _apis(cluster)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    body = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": now}}}}}
    patch = {"deployment": apps.patch_namespaced_deployment, "statefulset": apps.patch_namespaced_stateful_set,
             "daemonset": apps.patch_namespaced_daemon_set}.get(kind.lower())
    if not patch:
        raise ValueError("kind must be deployment, statefulset or daemonset")
    patch(name, namespace, body)
    return f"{kind}/{name} in {cname}:{namespace} restarted at {now}"


READ_TOOLS = [downstream_find_problem_pods, downstream_list_pods, downstream_get_warning_events,
              downstream_get_pod_logs]
WRITE_TOOLS = [downstream_rollout_restart]
if not (configured() or MOCK):  # no restricted Rancher token yet: offer nothing rather than failing tools
    READ_TOOLS, WRITE_TOOLS = [], []
ALL_TOOLS = READ_TOOLS + WRITE_TOOLS
