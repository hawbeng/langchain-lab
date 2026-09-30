"""HTTP API around the graph, with a Postgres checkpointer.

POST /chat     {"thread_id": "...", "message": "..."}
POST /resume   {"thread_id": "...", "approve": true|false}
GET  /threads/{thread_id}   -> persisted conversation (proves state lives in Postgres)
GET  /healthz

LangSmith tracing is automatic when LANGSMITH_TRACING=true and LANGSMITH_API_KEY are set.
"""
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from app.graph import build_graph

DB_URI = os.environ["DATABASE_URL"]  # postgresql://user:pass@host:5432/db
state = {}


@asynccontextmanager
async def lifespan(_app):
    pool = ConnectionPool(DB_URI, max_size=10, open=True,
                          kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
    saver = PostgresSaver(pool)
    saver.setup()  # creates checkpoint tables on first start (idempotent)
    state["graph"] = build_graph(checkpointer=saver)
    yield
    pool.close()


app = FastAPI(title="langgraph-k8s-demo", lifespan=lifespan)


class ChatIn(BaseModel):
    thread_id: str
    message: str


class ResumeIn(BaseModel):
    thread_id: str
    approve: bool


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
    graph, cfg = state["graph"], _cfg(body.thread_id)
    prior = len(graph.get_state(cfg).values.get("messages", []))
    result = graph.invoke(Command(resume={"approve": body.approve}), cfg)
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
