"""Offline test: scripted LLM + mocked K8s + real Postgres.

Verifies: tool routing, HITL interrupt on the write tool, and that a paused approval
survives a full 'pod restart' (new pool, new saver, new graph, same thread_id).
Run: DATABASE_URL=postgresql://... K8S_MOCK=1 python -m tests_offline
"""
import os

os.environ.setdefault("K8S_MOCK", "1")

from langchain_core.messages import AIMessage  # noqa: E402

import app.graph as g  # noqa: E402

SCRIPT = [
    AIMessage("", tool_calls=[{"name": "list_pods", "args": {"namespace": "demo"}, "id": "c1"},
                              {"name": "get_warning_events", "args": {"namespace": "demo"}, "id": "c2"}]),
    AIMessage("web-8a1c is in CrashLoopBackOff (12 restarts); events show BackOff."),
    AIMessage("", tool_calls=[{"name": "restart_deployment", "args": {"namespace": "demo", "name": "web"}, "id": "c3"}]),
    AIMessage("Done: deployment demo/web restarted."),
]


class Scripted:
    def bind_tools(self, _tools):
        return self

    def invoke(self, _msgs):
        return SCRIPT.pop(0)


g.default_model = lambda: Scripted()

from fastapi.testclient import TestClient  # noqa: E402

from app.server import app  # noqa: E402

T = "interview-demo-1"
with TestClient(app) as c:
    r = c.post("/chat", json={"thread_id": T, "message": "Why is web crashing in demo?"}).json()
    print("1 chat   :", r)
    assert r["status"] == "done" and r["tools_called"] == ["list_pods", "get_warning_events"]
    r = c.post("/chat", json={"thread_id": T, "message": "Restart it."}).json()
    print("2 chat   :", r)
    assert r["status"] == "awaiting_approval"

print("-- simulating pod restart: new pool / saver / graph --")
with TestClient(app) as c:
    t = c.get(f"/threads/{T}").json()
    print("3 thread :", t["pending_approval"], len(t["messages"]), "messages persisted")
    assert t["pending_approval"] and len(t["messages"]) == 7
    r = c.post("/resume", json={"thread_id": T, "approve": True}).json()
    print("4 resume :", r)
    assert r["status"] == "done" and "restarted" in r["answer"]
    t = c.get(f"/threads/{T}").json()
    assert any(m.get("tool") == "restart_deployment" and "restarted" in m["content"] for m in t["messages"])
print("ALL CHECKS PASSED")
