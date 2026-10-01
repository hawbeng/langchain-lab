"""HTTP API around the graph, with a Postgres checkpointer - plus the AI-ops pilot.

Chat (interview demo and ad-hoc questions):
  POST /chat     {"thread_id": "...", "message": "..."}
  POST /resume   {"thread_id": "...", "approve": true|false}
  GET  /threads/{thread_id}   -> persisted conversation (proves state lives in Postgres)
  GET  /healthz

AI-ops pilot (AIOPS_MONITOR=1; POSTs need header X-AIOps-Token = DASHBOARD_TOKEN):
  GET  /                       dashboard (incidents, root cause, approve/reject, audit log)
  GET  /api/status | /api/incidents | /api/actions
  POST /api/sweep                          run a monitor sweep now
  POST /api/incidents/{id}/decision        {"approve": bool, "by": "name"}
  POST /api/incidents/{id}/retriage

LangSmith tracing is automatic when LANGSMITH_TRACING=true and LANGSMITH_API_KEY are set.
"""
import asyncio
import hmac
import logging
import os
import pathlib
from contextlib import asynccontextmanager

# Configure logging before app modules import: toolsets load (and log MCP status) at import time.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from app import monitor, policy, store
from app.graph import ACTIVE_TOOLS, WRITE_NAMES, build_graph

log = logging.getLogger("aiops.server")
# Gemini's schema converter warns once per MCP tool about JSON-schema keys it ignores; not actionable.
logging.getLogger("langchain_google_genai._function_utils").setLevel(logging.ERROR)
DB_URI = os.environ["DATABASE_URL"]  # postgresql://user:pass@host:5432/db
MONITOR = os.environ.get("AIOPS_MONITOR") == "1"
TOOLSETS = os.environ.get("TOOLSETS", "k8s")
DASHBOARD = (pathlib.Path(__file__).parent / "dashboard.html")
state = {}


async def _monitor_loop():
    await asyncio.sleep(20)  # let the pod settle before the first sweep
    while True:
        try:
            await asyncio.to_thread(monitor.sweep, state["graph"], state["pool"])
        except Exception:  # noqa: BLE001 - logged in sweep; keep the loop alive
            pass
        await asyncio.sleep(monitor.SWEEP_SECONDS)


@asynccontextmanager
async def lifespan(_app):
    pool = ConnectionPool(DB_URI, max_size=10, open=True,
                          kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
    saver = PostgresSaver(pool)
    saver.setup()  # creates checkpoint tables on first start (idempotent)
    store.configure(pool)  # incident/audit tables (idempotent)
    state.update(pool=pool, graph=build_graph(checkpointer=saver))
    task = asyncio.create_task(_monitor_loop()) if MONITOR else None
    log.info("started: toolsets=%s mode=%s monitor=%s tools=%d", TOOLSETS, policy.MODE, MONITOR, len(ACTIVE_TOOLS))
    yield
    if task:
        task.cancel()
    pool.close()


app = FastAPI(title="langgraph-k8s-demo", lifespan=lifespan)


class ChatIn(BaseModel):
    thread_id: str
    message: str


class ResumeIn(BaseModel):
    thread_id: str
    approve: bool


class DecisionIn(BaseModel):
    approve: bool
    by: str


def _text(m):
    # Gemini/Anthropic return content as a list of blocks (text, signatures, ...); keep only text.
    if isinstance(m.content, str):
        return m.content
    return "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in m.content)


def _summarize(result, config, start_len):
    graph = state["graph"]
    msgs = result["messages"]
    new = msgs[start_len:]
    tools_called = [c["name"] for m in new if isinstance(m, AIMessage) for c in m.tool_calls]
    snap = graph.get_state(config)
    if snap.interrupts:
        return {"status": "awaiting_approval", "interrupt": snap.interrupts[0].value,
                "tools_called": tools_called}
    answer = _text(msgs[-1]) if isinstance(msgs[-1], AIMessage) else ""
    return {"status": "done", "answer": answer, "tools_called": tools_called}


def _cfg(thread_id):
    return {"configurable": {"thread_id": thread_id},
            "metadata": {"thread_id": thread_id}, "tags": ["k8s-demo"]}


def _resume_and_audit(cfg, approve, by, incident_id=None):
    """Resume a paused thread and write one audit row per write action it was waiting on."""
    graph = state["graph"]
    snap = graph.get_state(cfg)
    if not snap.interrupts:
        raise HTTPException(409, "nothing is awaiting approval on this thread")
    actions = snap.interrupts[0].value.get("actions", [])
    prior = len(snap.values.get("messages", []))
    result = graph.invoke(Command(resume={"approve": approve}), cfg)
    outputs = {m.name: _text(m) for m in result["messages"][prior:] if isinstance(m, ToolMessage)}
    for a in actions:
        store.record_action(a["tool"], a["args"], "approved" if approve else "rejected", decided_by=by,
                            result=outputs.get(a["tool"], ""), incident_id=incident_id,
                            thread_id=cfg["configurable"]["thread_id"])
    return result, prior


@app.post("/chat")
def chat(body: ChatIn):
    graph, cfg = state["graph"], _cfg(body.thread_id)
    prior = len(graph.get_state(cfg).values.get("messages", []))
    result = graph.invoke({"messages": [HumanMessage(body.message)]}, cfg)
    return _summarize(result, cfg, prior)


@app.post("/resume")
def resume(body: ResumeIn):
    cfg = _cfg(body.thread_id)
    result, prior = _resume_and_audit(cfg, body.approve, by="api:/resume")
    return _summarize(result, cfg, prior)


@app.get("/threads/{thread_id}")
def thread(thread_id: str):
    snap = state["graph"].get_state(_cfg(thread_id))
    msgs = snap.values.get("messages", [])
    return {
        "pending_approval": bool(snap.interrupts),
        "checkpoint_id": snap.config["configurable"].get("checkpoint_id"),
        "messages": [
            {"type": m.type,
             "content": _text(m)[:300],
             **({"tool_calls": [c["name"] for c in m.tool_calls]} if isinstance(m, AIMessage) and m.tool_calls else {}),
             **({"tool": m.name} if isinstance(m, ToolMessage) else {})}
            for m in msgs
        ],
    }


@app.get("/healthz")
def healthz():
    return {"ok": True, "pod": os.environ.get("HOSTNAME")}


# ---------------------------------------------------------------- AI-ops pilot
def _authz(token):
    expected = os.environ.get("DASHBOARD_TOKEN", "")
    if not expected or not token or not hmac.compare_digest(token, expected):
        raise HTTPException(401, "missing or wrong X-AIOps-Token")


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return DASHBOARD.read_text()


@app.get("/api/status")
def api_status():
    from app import downstream_tools
    return {"mode": policy.MODE, "monitor": MONITOR, "toolsets": TOOLSETS,
            "sweep_seconds": monitor.SWEEP_SECONDS, "downstream": downstream_tools.configured(),
            "write_tools": sorted(WRITE_NAMES) if policy.MODE != "observe" else [],
            "tools": sorted(t.name for t in ACTIVE_TOOLS),
            "cooldown_minutes": policy.COOLDOWN_MINUTES, "max_actions_per_hour": policy.MAX_ACTIONS_PER_HOUR,
            "last_sweep": store.last_sweep(), "pod": os.environ.get("HOSTNAME")}


@app.get("/api/incidents")
def api_incidents(hours: int = 24):
    return store.list_incidents(hours)


@app.get("/api/actions")
def api_actions(limit: int = 50):
    return store.list_actions(limit)


@app.post("/api/sweep")
def api_sweep(x_aiops_token: str = Header(default="")):
    _authz(x_aiops_token)
    stats = monitor.sweep(state["graph"], state["pool"])
    if stats is None:
        raise HTTPException(409, "a sweep is already running")
    return stats


@app.post("/api/incidents/{incident_id}/decision")
def api_decision(incident_id: int, body: DecisionIn, x_aiops_token: str = Header(default="")):
    _authz(x_aiops_token)
    inc = store.get(incident_id)
    if not inc or inc["status"] != "awaiting_approval":
        raise HTTPException(409, "incident is not awaiting approval")
    cfg = monitor.config(inc["thread_id"], inc)
    result, _ = _resume_and_audit(cfg, body.approve, by=body.by.strip()[:80] or "unknown", incident_id=incident_id)
    final = next((_text(m) for m in reversed(result["messages"]) if isinstance(m, AIMessage) and _text(m)), "")
    if body.approve:
        store.set_status(incident_id, "verifying", summary=f"{inc['summary']}\n\nAFTER APPROVAL ({body.by}): {final}",
                         verify_sweeps=0)
        store._q("UPDATE aiops_incidents SET action_at=now() WHERE id=%s", (incident_id,))
    else:
        store.set_status(incident_id, "triaged", summary=f"{inc['summary']}\n\nREJECTED by {body.by}: {final}")
    return store.get(incident_id)


@app.post("/api/incidents/{incident_id}/retriage")
def api_retriage(incident_id: int, x_aiops_token: str = Header(default="")):
    _authz(x_aiops_token)
    inc = store.get(incident_id)
    if not inc or inc["resolved_at"] or inc["status"] in ("awaiting_approval", "verifying"):
        raise HTTPException(409, "incident cannot be re-triaged in its current state")
    monitor.triage(state["graph"], incident_id)
    return store.get(incident_id)
