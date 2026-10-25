"""Rancher MCP server (rancher/rancher-ai-mcp in cattle-ai-agent-system) - the same server behind
Rancher's built-in Rancher, Fleet and Cluster Provisioning agents - exposed as `mcp_<tool>`.

The server offers every tool on one endpoint; like Rancher's agents (AIAgentConfig.toolSet) we pick
groups client-side with RANCHER_MCP_TOOLSETS (default: rancher,fleet,provisioning).

Writes (all approval-gated here, each with the server's own `<tool>Plan` dry-run attached to the
approval request; Rancher's agent config gates only some of them, e.g. not createCustomCluster):
  rancher       createKubernetesResource, patchKubernetesResource, createProject
  provisioning  createImportedCluster, createCustomCluster, createK3kCluster, scaleClusterNodePool
Plan tools are not offered to the model - they run automatically as previews.

Identity: headers R_token (restricted aiops-responder user) + R_url; the server calls Rancher as
that user, so Rancher RBAC applies per cluster. Secret/token kinds are refused here as well.

  RANCHER_MCP_URL        default http://rancher-mcp-server.cattle-ai-agent-system.svc/
  RANCHER_MCP_TOOLSETS   rancher,fleet,provisioning
  RANCHER_URL, RANCHER_TOKEN   same restricted identity as the downstream toolset

Enable with TOOLSETS=...,rancher_mcp.
"""
import logging
import os

from app import mcp_common

log = logging.getLogger("aiops.mcp")
MCP_URL = os.environ.get("RANCHER_MCP_URL", "http://rancher-mcp-server.cattle-ai-agent-system.svc/")
GROUPS = {
    "rancher": {"listClusters", "getKubernetesResource", "listKubernetesResources", "inspectPod", "getDeployment",
                "getNodeMetrics", "getResourceUsage", "getClusterImages", "listProjects", "getProject",
                "createKubernetesResource", "patchKubernetesResource", "createProject"},
    "fleet": {"listGitRepos", "getGitRepo", "getBundle", "analyzeFleetResources"},
    "provisioning": {"analyzeCluster", "analyzeClusterMachines", "getClusterMachine", "listSupportedKubernetesVersions",
                     "listK3kClusters", "createImportedCluster", "createCustomCluster", "createK3kCluster",
                     "scaleClusterNodePool"},
}
WRITE = {"createKubernetesResource", "patchKubernetesResource", "createProject", "createImportedCluster",
         "createCustomCluster", "createK3kCluster", "scaleClusterNodePool"}
DENY_KINDS = {"secret", "secrets", "token", "tokens", "serviceaccounttoken", "clusterregistrationtoken"}


def _no_credentials(args):
    if str(args.get("kind", "")).replace(" ", "").lower() in DENY_KINDS:
        raise PermissionError("reading or changing credentials is not allowed for the AI-ops agent")


def _load():
    if not (os.environ.get("RANCHER_TOKEN") and os.environ.get("RANCHER_URL")):
        log.warning("rancher_mcp toolset needs RANCHER_TOKEN and RANCHER_URL; loading no Rancher MCP tools")
        return [], [], {}
    server = mcp_common.load_server("rancher", MCP_URL, {
        "R_token": os.environ["RANCHER_TOKEN"], "R_url": os.environ["RANCHER_URL"].rstrip("/")})
    groups = [g.strip() for g in os.environ.get("RANCHER_MCP_TOOLSETS", "rancher,fleet,provisioning").split(",") if g.strip()]
    wanted = set().union(*(GROUPS[g] for g in groups if g in GROUPS)) if groups else set()
    reads, writes, previews = [], [], {}
    for name in sorted(wanted & server.keys()):
        group = next(g for g, names in GROUPS.items() if name in names)
        if name in WRITE:
            writes.append(mcp_common.wrap(server[name], f"mcp_{name}",
                                          f"(Rancher MCP: {group}) WRITE action: requires human approval.", _no_credentials))
            plan = server.get(f"{name}Plan")
            if plan:
                previews[f"mcp_{name}"] = _previewer(plan)
        else:
            reads.append(mcp_common.wrap(server[name], f"mcp_{name}", f"(Rancher MCP: {group})", _no_credentials))
    missing = wanted - server.keys()
    if server and missing:
        log.info("Rancher MCP server does not offer: %s", sorted(missing))
    return reads, writes, previews


def _previewer(plan_tool):
    def preview(args):
        try:
            return mcp_common.text(mcp_common.run(plan_tool.ainvoke(args)))[:3000]
        except Exception as e:  # noqa: BLE001
            return f"(preview unavailable: {type(e).__name__}: {e})"
    return preview


def reload():
    """Retry loading (the MCP server may have been down when the pod started). See toolsets.load(refresh=True)."""
    global READ_TOOLS, WRITE_TOOLS, PREVIEWS, ALL_TOOLS
    READ_TOOLS, WRITE_TOOLS, PREVIEWS = _load()
    ALL_TOOLS = READ_TOOLS + WRITE_TOOLS


READ_TOOLS, WRITE_TOOLS, PREVIEWS, ALL_TOOLS = [], [], {}, []
reload()
