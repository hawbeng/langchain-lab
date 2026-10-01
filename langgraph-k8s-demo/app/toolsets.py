"""Pick the agent's tools from TOOLSETS (comma-separated), so one graph serves several roles.

  k8s      - workload ops in one cluster (the interview demo; default)
  rancher     - fleet-wide AI ops from Rancher Manager's local cluster
  downstream  - drill into workloads inside managed clusters via Rancher's proxy (needs RANCHER_TOKEN)
"""
import os


def load(names=None):
    names = names or [s.strip() for s in os.environ.get("TOOLSETS", "k8s").split(",") if s.strip()]
    tools, writes = [], []
    for name in names:
        if name == "k8s":
            from app import k8s_tools as m
        elif name == "rancher":
            from app import rancher_tools as m
        elif name == "downstream":
            from app import downstream_tools as m
        else:
            raise ValueError(f"unknown toolset '{name}' (expected k8s, rancher or downstream)")
        tools += m.ALL_TOOLS
        writes += m.WRITE_TOOLS
    return tools, writes


ALL_TOOLS, WRITE_TOOLS = load()
