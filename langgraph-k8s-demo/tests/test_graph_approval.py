"""Graph-level safety: a write pauses for approval before running; a rejected write never runs;
a policy-blocked write never reaches the approval queue. Scripted model, mocked K8s, in-memory state."""
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

import app.graph as g
from app import policy


class Scripted:
    def __init__(self, script):
        self.script = list(script)

    def bind_tools(self, _tools):
        return self

    def invoke(self, _msgs):
        return self.script.pop(0)


RESTART = AIMessage("", tool_calls=[{"name": "restart_deployment", "args": {"namespace": "demo", "name": "web"},
                                     "id": "w1"}])


def run(script, thread):
    graph = g.build_graph(checkpointer=InMemorySaver(), model=Scripted(script))
    cfg = {"configurable": {"thread_id": thread}}
    graph.invoke({"messages": [HumanMessage("restart web")]}, cfg)
    return graph, cfg


def tool_results(graph, cfg):
    return [m for m in graph.get_state(cfg).values["messages"] if isinstance(m, ToolMessage)]


def test_write_pauses_before_executing():
    graph, cfg = run([RESTART, AIMessage("done")], "pause")
    snap = graph.get_state(cfg)
    assert snap.interrupts, "write must pause for approval"
    assert snap.interrupts[0].value["actions"] == [{"tool": "restart_deployment",
                                                    "args": {"namespace": "demo", "name": "web"}}]
    assert tool_results(graph, cfg) == [], "nothing may execute before approval"


def test_approved_write_executes():
    graph, cfg = run([RESTART, AIMessage("done")], "approve")
    graph.invoke(Command(resume={"approve": True}), cfg)
    assert "restarted" in tool_results(graph, cfg)[0].content


def test_rejected_write_never_executes():
    graph, cfg = run([RESTART, AIMessage("ok, not restarting")], "reject")
    graph.invoke(Command(resume={"approve": False}), cfg)
    assert tool_results(graph, cfg)[0].content.startswith("REJECTED")


def test_policy_block_skips_approval_queue(monkeypatch):
    monkeypatch.setattr(policy, "ALLOWED_WRITE_TOOLS", set())
    graph, cfg = run([RESTART, AIMessage("blocked, recommending manual fix")], "blocked")
    assert not graph.get_state(cfg).interrupts
    assert tool_results(graph, cfg)[0].content.startswith("BLOCKED by policy")


def test_read_tools_run_without_approval():
    read = AIMessage("", tool_calls=[{"name": "list_pods", "args": {"namespace": "demo"}, "id": "r1"}])
    graph, cfg = run([read, AIMessage("all good")], "read")
    assert not graph.get_state(cfg).interrupts
    assert "CrashLoopBackOff" in tool_results(graph, cfg)[0].content
