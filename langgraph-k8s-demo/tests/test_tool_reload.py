"""An MCP server that was down at startup is picked up later without a pod restart."""
from langchain_core.tools import tool

import app.graph as g
from app import toolsets


@tool
def mcp_inspectPod(cluster: str) -> str:  # noqa: N802 - mirrors the MCP tool name
    """Inspect a pod."""
    return "ok"


def test_reload_tools_installs_mcp_tools_that_came_back(monkeypatch):
    before = (list(g.ACTIVE_TOOLS), set(g.WRITE_NAMES), dict(g.PREVIEWS))
    base = list(toolsets.ALL_TOOLS)
    try:
        monkeypatch.setattr(toolsets, "load", lambda refresh=False: (base, list(toolsets.WRITE_TOOLS), {}))
        assert g.reload_tools() is False, "nothing new -> no graph rebuild"
        monkeypatch.setattr(toolsets, "load", lambda refresh=False: (base + [mcp_inspectPod],
                                                                    list(toolsets.WRITE_TOOLS), {}))
        assert g.reload_tools() is True and "mcp_inspectPod" in g.TOOLS_BY_NAME
    finally:
        g.set_tools(before[0], [t for t in before[0] if t.name in before[1]], before[2])


def test_missing_mcp_lists_requested_mcp_toolsets_without_tools(monkeypatch):
    monkeypatch.setenv("TOOLSETS", "k8s")
    assert toolsets.missing_mcp() == []
