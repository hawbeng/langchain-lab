"""What the model is sent: fewer tool definitions for triage, compact MCP results."""
import app.graph as g
from app import mcp_common, monitor


class Capture:
    def __init__(self):
        self.bound = None

    def bind_tools(self, tools):
        self.bound = [t.name for t in tools]
        return self


def test_triage_graph_is_not_offered_excluded_tools():
    full, triage = Capture(), Capture()
    g.build_graph(model=full)
    g.build_graph(model=triage, exclude={"restart_deployment"})
    assert "restart_deployment" in full.bound and "restart_deployment" not in triage.bound
    assert set(full.bound) - set(triage.bound) == {"restart_deployment"}


def test_triage_never_gets_provisioning_tools():
    assert {"mcp_createK3kCluster", "mcp_createCustomCluster", "mcp_scaleClusterNodePool"} <= monitor.TRIAGE_EXCLUDE


def test_empty_mcp_result_becomes_an_explicit_error():
    # Rancher MCP returns an empty text block for permission/TLS failures: say so instead of sending ''
    assert mcp_common.text([{"type": "text", "text": ""}]) == mcp_common.EMPTY
    assert mcp_common.text('{"llm": {"pods": 1}}') == '{"pods":1}'


def test_mcp_result_is_capped():
    out = mcp_common.text("x" * 10_000)
    assert len(out) < mcp_common.MAX_CHARS + 60 and out.endswith("(10000 chars)")
