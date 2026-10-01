"""Execute (or reject) the write actions a paused agent thread is waiting on - one code path for human
approvals, vetoes and veto-window auto-approvals. Every action gets an audit row with who decided."""
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from app import store


def text(m):
    if isinstance(m.content, str):
        return m.content
    return "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in m.content)


class NothingPending(Exception):
    pass


def resume_and_audit(graph, cfg, approve, by, incident_id=None):
    """Resume a paused thread. Returns (result, prior_len, outputs, blocked) where outputs maps tool name
    -> tool result and blocked lists actions the policy refused at execution time."""
    snap = graph.get_state(cfg)
    if not snap.interrupts:
        raise NothingPending("nothing is awaiting approval on this thread")
    actions = snap.interrupts[0].value.get("actions", [])
    prior = len(snap.values.get("messages", []))
    result = graph.invoke(Command(resume={"approve": approve}), cfg)
    outputs = {m.name: text(m) for m in result["messages"][prior:] if isinstance(m, ToolMessage)}
    blocked = [a["tool"] for a in actions if outputs.get(a["tool"], "").startswith("BLOCKED by policy")]
    for a in actions:
        store.record_action(a["tool"], a["args"], "approved" if approve else "rejected", decided_by=by,
                            result=outputs.get(a["tool"], ""), incident_id=incident_id,
                            thread_id=cfg["configurable"]["thread_id"])
    return result, prior, outputs, blocked


def final_answer(result):
    return next((text(m) for m in reversed(result["messages"]) if isinstance(m, AIMessage) and text(m)), "")
