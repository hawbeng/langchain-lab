"""HTTP API around the graph, with a Postgres checkpointer - plus the AI-ops pilot.

Chat (interview demo and ad-hoc questions):
  POST /chat     {"thread_id": "...", "message": "..."}
  POST /resume   {"thread_id": "...", "approve": true|false}
  GET  /threads/{thread_id}   -> persisted conversation (proves state lives in Postgres)
  GET  /healthz

AI-ops pilot (AIOPS_MONITOR=1). With DASHBOARD_TOKEN set, every route except /healthz and /login needs
header X-AIOps-Token or the /login session cookie (see app/auth.py):
  GET  /                       dashboard (incidents, root cause, approve/reject, audit log)
  GET  /api/status | /api/incidents | /api/actions
  POST /api/sweep                          run a monitor sweep now
  POST /api/incidents/{id}/decision        {"approve": bool, "by": "name"}
  POST /api/incidents/{id}/retriage

LangSmith tracing is automatic when LANGSMITH_TRACING=true and LANGSMITH_API_KEY are set.
"""
import asyncio
import logging
import os
import pathlib
from contextlib import asynccontextmanager

# Configure logging before app modules import: toolsets load (and log MCP status) at import time.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from app import actions, auth, monitor, notify, policy, store, toolsets
from app import graph as agent_graph
from app.graph import build_graph


def _build_graphs(saver):
    """chat: every tool; triage (monitor, incident decisions, re-triage): no provisioning or Rancher MCP tools."""
    return {"graph": build_graph(checkpointer=saver),
            "triage_graph": build_graph(checkpointer=saver,
                                        exclude=monitor.triage_exclude(t.name for t in agent_graph.ACTIVE_TOOLS))}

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
            await asyncio.to_thread(monitor.sweep, state["triage_graph"], state["pool"])
        except Exception:  # noqa: BLE001 - logged in sweep; keep the loop alive
            pass
        await asyncio.sleep(monitor.SWEEP_SECONDS)


async def _tools_loop():
    """MCP servers that were down when this pod started (e.g. after a cluster reboot) are retried with backoff
    (30s doubling to 15m) until they load; then the graph is rebuilt with the new tools. Paused approvals are
    unaffected: they live in the Postgres checkpointer, not in the graph object."""
    delay = 30
    while toolsets.missing_mcp():
        await asyncio.sleep(delay)
        delay = min(delay * 2, 900)
        try:
            if await asyncio.to_thread(agent_graph.reload_tools):
                state.update(_build_graphs(state["saver"]))
                log.info("tools reloaded: %d tools (still missing: %s)", len(agent_graph.ACTIVE_TOOLS),
                         toolsets.missing_mcp() or "none")
        except Exception:  # noqa: BLE001 - keep retrying
            log.exception("reloading MCP tools failed")


async def _executor_loop():
    """Run LOW-risk actions whose veto window has expired (claimed row-by-row, safe with replicas)."""
    while True:
        await asyncio.sleep(monitor.EXECUTOR_SECONDS)
        try:
            await asyncio.to_thread(monitor.execute_due, state["triage_graph"])
        except Exception:  # noqa: BLE001
            log.exception("auto-remediation executor failed")


@asynccontextmanager
async def lifespan(_app):
    pool = ConnectionPool(DB_URI, max_size=10, open=True,
                          kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
    saver = PostgresSaver(pool)
    saver.setup()  # creates checkpoint tables on first start (idempotent)
    store.configure(pool)  # incident/audit tables (idempotent)
    state.update(pool=pool, saver=saver, **_build_graphs(saver))
    tasks = [asyncio.create_task(_monitor_loop()), asyncio.create_task(_executor_loop())] if MONITOR else []
    if toolsets.missing_mcp():
        log.warning("MCP toolsets without tools at startup: %s - retrying in the background", toolsets.missing_mcp())
        tasks.append(asyncio.create_task(_tools_loop()))
    log.info("started: toolsets=%s mode=%s auto_approve=%s veto=%sm notify=%s monitor=%s tools=%d", TOOLSETS,
             policy.MODE, policy.AUTO_APPROVE, policy.VETO_MINUTES, notify.enabled(), MONITOR, len(agent_graph.ACTIVE_TOOLS))
    yield
    for t in tasks:
        t.cancel()
    pool.close()


app = FastAPI(title="langgraph-k8s-demo", lifespan=lifespan)


@app.middleware("http")
async def require_auth(request: Request, call_next):
    """Pilot only (DASHBOARD_TOKEN set): token header or login cookie on everything but /healthz and /login."""
    verdict = auth.decide(request.method, request.url.path, request.headers, request.cookies)
    if verdict == "allow":
        return await call_next(request)
    if verdict == "login":
        return RedirectResponse("/login", status_code=303)
    if verdict == "csrf":
        return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
    return JSONResponse({"detail": "authentication required"}, status_code=401)


@app.get("/login", response_class=HTMLResponse)
def login_page():
    return auth.LOGIN_PAGE.replace("__ERROR__", "")


@app.post("/login")
async def login(request: Request):
    token = (parse_qs((await request.body()).decode())).get("token", [""])[0]
    if not auth.token_ok(token):
        await asyncio.sleep(1)  # slow down guessing
        page = auth.LOGIN_PAGE.replace("__ERROR__", '<div class="err">Wrong token.</div>')
        return HTMLResponse(page, status_code=401)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(auth.COOKIE, auth.session_value(), max_age=auth.SESSION_HOURS * 3600, httponly=True,
                    samesite="strict", secure=auth.is_https(request.headers, request.url.scheme))
    return resp


@app.post("/logout")
def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE)
    return resp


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


@app.post("/chat")
def chat(body: ChatIn):
    graph, cfg = state["graph"], _cfg(body.thread_id)
    prior = len(graph.get_state(cfg).values.get("messages", []))
    result = graph.invoke({"messages": [HumanMessage(body.message)]}, cfg)
    return _summarize(result, cfg, prior)


@app.post("/resume")
def resume(body: ResumeIn):
    cfg = _cfg(body.thread_id)
    try:
        result, prior, _, _ = actions.resume_and_audit(state["graph"], cfg, body.approve, by="api:/resume")
    except actions.NothingPending as e:
        raise HTTPException(409, str(e)) from e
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
def _authz():
    # The middleware already authenticated the caller; pilot write endpoints also need a token to exist at all.
    if not auth.enabled():
        raise HTTPException(401, "DASHBOARD_TOKEN is not configured")


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return DASHBOARD.read_text()


@app.get("/api/status")
def api_status():
    from app import downstream_tools
    return {"mode": policy.MODE, "monitor": MONITOR, "toolsets": TOOLSETS,
            "sweep_seconds": monitor.SWEEP_SECONDS, "downstream": downstream_tools.configured(),
            "write_tools": sorted(agent_graph.WRITE_NAMES) if policy.MODE != "observe" else [],
            "tools": sorted(t.name for t in agent_graph.ACTIVE_TOOLS),
            "missing_toolsets": toolsets.missing_mcp(),
            "cooldown_minutes": policy.COOLDOWN_MINUTES, "max_actions_per_hour": policy.MAX_ACTIONS_PER_HOUR,
            "auto_approve": policy.AUTO_APPROVE, "veto_minutes": policy.VETO_MINUTES, "notify": notify.enabled(),
            "last_sweep": store.last_sweep(), "pod": os.environ.get("HOSTNAME")}


@app.get("/api/incidents")
def api_incidents(hours: int = 24):
    return store.list_incidents(hours)


@app.get("/api/actions")
def api_actions(limit: int = 50):
    return store.list_actions(limit)


@app.post("/api/sweep")
def api_sweep():
    _authz()
    stats = monitor.sweep(state["triage_graph"], state["pool"])
    if stats is None:
        raise HTTPException(409, "a sweep is already running")
    return stats


@app.post("/api/incidents/{incident_id}/decision")
def api_decision(incident_id: int, body: DecisionIn):
    _authz()
    # Atomic claim: a human decision and the veto-window executor can never both act on one incident.
    inc = store.claim(incident_id, ("awaiting_approval", "auto_pending"))
    if not inc:
        raise HTTPException(409, "incident is not waiting for a decision (already decided or executed)")
    who = body.by.strip()[:80] or "unknown"
    if inc.get("auto_execute_at") and not body.approve:
        who = f"{who} (veto)"
    return monitor.execute(state["triage_graph"], inc, body.approve, by=who)


@app.post("/api/incidents/{incident_id}/retriage")
def api_retriage(incident_id: int):
    _authz()
    inc = store.get(incident_id)
    if not inc or inc["resolved_at"] or inc["status"] in ("awaiting_approval", "auto_pending", "executing", "verifying"):
        raise HTTPException(409, "incident cannot be re-triaged in its current state")
    monitor.triage(state["triage_graph"], incident_id)
    return store.get(incident_id)
