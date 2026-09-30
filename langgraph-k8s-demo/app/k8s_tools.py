"""Kubernetes tools for the cluster-ops agent.

Read-only tools run freely. The one write tool (restart_deployment) is gated by a
human-in-the-loop interrupt in the graph, and the pod's ServiceAccount is only
allowed to patch Deployments in the sandbox namespace (see k8s/10-rbac.yaml).

Set K8S_MOCK=1 to run without a cluster (used for local tests).
"""
import datetime as dt
import os
import re

from langchain_core.tools import tool

MOCK = os.environ.get("K8S_MOCK") == "1"
_core = _apps = None


def _clients():
    global _core, _apps
    if _core is None:
        from kubernetes import client, config

        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        _core, _apps = client.CoreV1Api(), client.AppsV1Api()
    return _core, _apps


@tool
def list_nodes() -> str:
    """List cluster nodes with their Ready status and kubelet version."""
    if MOCK:
        return "node-1 Ready v1.33.3+rke2r1\nnode-2 Ready v1.33.3+rke2r1"
    core, _ = _clients()
    lines = []
    for n in core.list_node().items:
        ready = next((c.status for c in n.status.conditions if c.type == "Ready"), "Unknown")
        lines.append(f"{n.metadata.name} Ready={ready} {n.status.node_info.kubelet_version}")
    return "\n".join(lines) or "no nodes"


@tool
def list_pods(namespace: str) -> str:
    """List pods in a namespace with phase and restart count."""
    if MOCK:
        return "web-7d9f Running restarts=0\nweb-8a1c CrashLoopBackOff restarts=12"
    core, _ = _clients()
    lines = []
    for p in core.list_namespaced_pod(namespace).items:
        restarts = sum(cs.restart_count for cs in (p.status.container_statuses or []))
        reason = next(
            (cs.state.waiting.reason for cs in (p.status.container_statuses or [])
             if cs.state and cs.state.waiting), None)
        lines.append(f"{p.metadata.name} {reason or p.status.phase} restarts={restarts}")
    return "\n".join(lines) or f"no pods in {namespace}"


@tool
def get_warning_events(namespace: str) -> str:
    """Get recent Warning events in a namespace (useful for diagnosing failures)."""
    if MOCK:
        return "BackOff pod/web-8a1c: Back-off restarting failed container"
    core, _ = _clients()
    evs = [e for e in core.list_namespaced_event(namespace).items if e.type == "Warning"]
    evs = sorted(evs, key=lambda e: e.last_timestamp or e.event_time or dt.datetime.min.replace(tzinfo=dt.timezone.utc))[-15:]
    return "\n".join(
        f"{e.reason} {e.involved_object.kind}/{e.involved_object.name}: {e.message}" for e in evs
    ) or f"no warning events in {namespace}"


_SECRET_RE = re.compile(r"(?i)\b([\w.-]*(?:password|passwd|secret|token|api[_-]?key)[\w.-]*)\s*([=:])\s*\S+")


@tool
def get_pod_logs(namespace: str, pod: str, tail_lines: int = 50) -> str:
    """Get recent logs from a pod. For a crash-looping pod this returns the logs of the
    last crashed container, which usually shows the root cause. Secret-looking values are redacted."""
    if MOCK:
        return "[previous container] FATAL: DB_PASSWORD not set"
    from kubernetes.client.rest import ApiException

    core, _ = _clients()
    tail_lines = max(1, min(int(tail_lines), 200))
    out = []
    for previous in (True, False):  # crashed container first, then the current one
        try:
            text = core.read_namespaced_pod_log(pod, namespace, tail_lines=tail_lines, previous=previous,
                                                _preload_content=False).data.decode("utf-8", "replace")
        except ApiException as e:
            if e.status == 403:
                raise  # RBAC boundary: surface it to the model as-is
            continue  # e.g. no previous container yet, or current one not started
        if text.strip():
            out.append(f"[{'previous' if previous else 'current'} container]\n{text.strip()}")
    logs = "\n".join(out) or f"no logs available for {namespace}/{pod}"
    return _SECRET_RE.sub(r"\1\2<redacted>", logs)[-4000:]


@tool
def restart_deployment(namespace: str, name: str) -> str:
    """Rollout-restart a Deployment. WRITE action: requires human approval."""
    if MOCK:
        return f"deployment {namespace}/{name} restarted"
    _, apps = _clients()
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    body = {"spec": {"template": {"metadata": {"annotations": {
        "kubectl.kubernetes.io/restartedAt": now}}}}}
    apps.patch_namespaced_deployment(name, namespace, body)
    return f"deployment {namespace}/{name} restarted at {now}"


READ_TOOLS = [list_nodes, list_pods, get_warning_events, get_pod_logs]
WRITE_TOOLS = [restart_deployment]
ALL_TOOLS = READ_TOOLS + WRITE_TOOLS
