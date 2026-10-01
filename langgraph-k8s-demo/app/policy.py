"""Guardrails evaluated for every write tool call BEFORE it can even ask for human approval.

A blocked call never reaches the approval queue; the model is told why and falls back to
recommending a manual fix. Every block is written to the audit log.

  AIOPS_MODE=observe          no write actions at all (write tools are not even offered)
  AIOPS_MODE=propose          writes allowed, each one pauses for human approval (default)
  AIOPS_COOLDOWN_MINUTES      same action on the same target not repeated within this window (30)
  AIOPS_MAX_ACTIONS_PER_HOUR  global cap on approved actions (5)
"""
import os
import re

from app import store

MODE = os.environ.get("AIOPS_MODE", "propose")
COOLDOWN_MINUTES = int(os.environ.get("AIOPS_COOLDOWN_MINUTES", "30"))
MAX_ACTIONS_PER_HOUR = int(os.environ.get("AIOPS_MAX_ACTIONS_PER_HOUR", "5"))

# Write tools the pilot may propose at all. Anything else is refused even if a toolset offers it.
ALLOWED_WRITE_TOOLS = {"restart_deployment", "fleet_force_redeploy", "restart_rancher_component",
                       "downstream_rollout_restart",
                       # Rancher MCP server (Rancher + Cluster Provisioning toolsets)
                       "mcp_createKubernetesResource", "mcp_patchKubernetesResource", "mcp_createProject",
                       "mcp_createImportedCluster", "mcp_createCustomCluster", "mcp_createK3kCluster",
                       "mcp_scaleClusterNodePool"}
# Never created/patched through the generic MCP resource tools: credentials, RBAC, admission, CRDs.
DENIED_KINDS = {"secret", "serviceaccount", "role", "rolebinding", "clusterrole", "clusterrolebinding",
                "customresourcedefinition", "mutatingwebhookconfiguration", "validatingwebhookconfiguration",
                "namespace", "node", "persistentvolume", "storageclass", "networkpolicy"}
MAX_NODE_POOL_STEP = 2
# Never touched by downstream remediation: platform, Rancher, Fleet, Harvester, storage.
PROTECTED_NS = re.compile(r"^(kube-.*|cattle-.*|fleet-.*|harvester-.*|longhorn-system|cert-manager|rancher-aiops)$")


def check(tool, args):
    """Return None if the call may proceed to approval, else a human-readable reason."""
    reason = _check(tool, args or {})
    if reason and store.enabled():
        store.record_action(tool, args or {}, "blocked", decided_by="policy", result=reason)
    return reason


def _check(tool, args):
    if MODE == "observe":
        return "AIOPS_MODE=observe: remediation is disabled"
    if tool not in ALLOWED_WRITE_TOOLS:
        return f"{tool} is not on the pilot's allowed-action list"
    namespaced_writes = ("downstream_rollout_restart", "mcp_patchKubernetesResource", "mcp_createKubernetesResource")
    if tool in namespaced_writes and PROTECTED_NS.match(str(args.get("namespace", ""))):
        return f"namespace {args.get('namespace')} is protected (platform/system namespace)"
    if tool in ("mcp_patchKubernetesResource", "mcp_createKubernetesResource"):
        if not args.get("namespace"):
            return "cluster-scoped resources are not allowed"
        if str(args.get("kind", "")).replace(" ", "").lower() in DENIED_KINDS:
            return f"kind {args.get('kind')} is not allowed (credentials, RBAC, admission, CRDs, cluster-level)"
    if tool == "mcp_scaleClusterNodePool":
        if args.get("desiredSize") is not None and int(args["desiredSize"]) < 1:
            return "scaling a node pool to zero is not allowed"
        step = max(int(args.get("amountToAdd") or 0), int(args.get("amountToSubtract") or 0))
        if step > MAX_NODE_POOL_STEP:
            return f"node pool changes are limited to {MAX_NODE_POOL_STEP} nodes per action"
    if store.enabled():
        if store.recently_approved(tool, args, COOLDOWN_MINUTES):
            return f"the same action already ran in the last {COOLDOWN_MINUTES} minutes (cooldown)"
        if store.approved_count(60) >= MAX_ACTIONS_PER_HOUR:
            return f"hourly action budget reached ({MAX_ACTIONS_PER_HOUR}/h)"
    return None
