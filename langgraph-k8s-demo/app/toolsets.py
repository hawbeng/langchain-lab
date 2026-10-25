"""Pick the agent's tools from TOOLSETS (comma-separated), so one graph serves several roles.

  k8s      - workload ops in one cluster (the interview demo; default)
  rancher     - fleet-wide AI ops from Rancher Manager's local cluster
  downstream  - drill into workloads inside managed clusters via Rancher's proxy (needs RANCHER_TOKEN)
  rancher_mcp - Rancher's own MCP server (Rancher, Fleet, Cluster Provisioning toolsets)
  appco       - SUSE Application Collection MCP server (read-only)
"""
import os


def requested():
    return [s.strip() for s in os.environ.get("TOOLSETS", "k8s").split(",") if s.strip()]


def load(names=None, refresh=False):
    """(tools, write tools, previews). refresh=True retries MCP toolsets that came up empty (server down at
    startup); the others are static."""
    names = names or requested()
    tools, writes, previews = [], [], {}
    for name in names:
        if name == "k8s":
            from app import k8s_tools as m
        elif name == "rancher":
            from app import rancher_tools as m
        elif name == "downstream":
            from app import downstream_tools as m
        elif name == "rancher_mcp":
            from app import mcp_tools as m
        elif name == "appco":
            from app import appco_tools as m
        else:
            raise ValueError(f"unknown toolset '{name}' (expected k8s, rancher, downstream, rancher_mcp or appco)")
        if refresh and name in MCP_TOOLSETS and not m.ALL_TOOLS:
            m.reload()
        tools += m.ALL_TOOLS
        writes += m.WRITE_TOOLS
        previews.update(getattr(m, "PREVIEWS", {}))
    # Fewer, non-overlapping tools = more reliable tool choice: once Rancher MCP is live its
    # inspectPod / listKubernetesResources cover these downstream read tools.
    if any(t.name == "mcp_inspectPod" for t in tools):
        tools = [t for t in tools if t.name not in OVERLAPPED_BY_MCP]
    return tools, writes, previews


def missing_mcp():
    """Requested MCP toolsets that currently offer no tools (server was unreachable, or credentials missing)."""
    import importlib

    return [n for n in requested() if n in MCP_TOOLSETS
            and not importlib.import_module(f"app.{MCP_TOOLSETS[n]}").ALL_TOOLS]


MCP_TOOLSETS = {"rancher_mcp": "mcp_tools", "appco": "appco_tools"}
OVERLAPPED_BY_MCP = {"downstream_list_pods", "downstream_get_warning_events", "downstream_get_pod_logs"}


# PREVIEWS: write tool -> dry-run function whose output is attached to the approval request
ALL_TOOLS, WRITE_TOOLS, PREVIEWS = load()
