r"""Cluster-ops agent built as an explicit LangGraph StateGraph.

    START -> agent --(tool calls?)--> tools -> agent ... -> END
                                   \-> END

- agent: LLM with tools bound
- tools: executes tool calls; if any call is a WRITE tool, it first pauses the graph
  with interrupt() and waits for a human decision (resumed via Command(resume=...)).
- State is persisted by whatever checkpointer is passed in (Postgres in-cluster),
  so a paused approval survives a pod restart.
"""
import os

from langchain.chat_models import init_chat_model
from langchain_core.messages import SystemMessage, ToolMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import interrupt

from app import policy, toolsets

SYSTEM = (
    "You are an operations assistant for a SUSE Rancher lab (Rancher Manager, RKE2, Harvester, Fleet). "
    "Use tools to inspect the environment before answering; never guess resource names. "
    "Clusters may be named by display name or ID. Status reported for a disconnected cluster, or by a "
    "Fleet agent that has not checked in recently, is last-known and may be stale - say so. "
    "When a pod is failing, read its logs to find the root cause before recommending a fix. "
    "Only take a write action (e.g. restart, redeploy) when the user asks for it or the evidence clearly calls for it. "
    "Write tools are approval-gated by the system: calling one automatically pauses for a human to "
    "approve or reject it, so never ask for confirmation in text - call the tool. "
    "If the user asks for a restart but the evidence shows it will not fix the problem "
    "(e.g. missing configuration), still call the tool, and after it runs say plainly that the "
    "restart won't fix the root cause and what will. Keep answers short and cite what the tools returned."
)

# Model-specific additions, e.g. "/no_think" to turn off Qwen3 thinking mode on local models.
SYSTEM_EXTRA = os.environ.get("SYSTEM_PROMPT_EXTRA", "")

WRITE_NAMES, ACTIVE_TOOLS, TOOLS_BY_NAME, PREVIEWS = set(), [], {}, {}


def set_tools(all_tools, write_tools, previews):
    """Install the agent's tools (chosen by TOOLSETS). Graphs built afterwards bind the new set."""
    global WRITE_NAMES, ACTIVE_TOOLS, TOOLS_BY_NAME, PREVIEWS
    WRITE_NAMES = {t.name for t in write_tools}
    # observe mode: the model is never even offered a write tool
    ACTIVE_TOOLS = [t for t in all_tools if policy.MODE != "observe" or t.name not in WRITE_NAMES]
    TOOLS_BY_NAME = {t.name: t for t in ACTIVE_TOOLS}
    PREVIEWS = previews


def reload_tools():
    """Retry MCP toolsets that were unreachable at startup. Returns True if the tool set changed (then rebuild
    the graph with build_graph so the model is offered the new tools)."""
    before = set(TOOLS_BY_NAME)
    set_tools(*toolsets.load(refresh=True))
    return set(TOOLS_BY_NAME) != before


set_tools(toolsets.ALL_TOOLS, toolsets.WRITE_TOOLS, toolsets.PREVIEWS)


def default_model():
    # e.g. MODEL="google_genai:gemini-2.5-flash", "anthropic:claude-sonnet-4-5" or "openai:gpt-4.1-mini".
    # For a self-hosted vLLM endpoint: MODEL="openai:<served-model-name>" + OPENAI_BASE_URL.
    return init_chat_model(os.environ.get("MODEL", "google_genai:gemini-2.5-flash"), temperature=0)


def build_graph(checkpointer=None, model=None, exclude=()):
    """exclude: tool names NOT offered to the model (every tool definition is re-sent on every model call).
    Excluded tools still execute if a checkpointed thread already asked for them."""
    llm = (model or default_model()).bind_tools([t for t in ACTIVE_TOOLS if t.name not in exclude])

    def agent(state: MessagesState):
        return {"messages": [llm.invoke([SystemMessage(f"{SYSTEM} {SYSTEM_EXTRA}".strip()), *state["messages"]])]}

    def tools(state: MessagesState):
        calls = state["messages"][-1].tool_calls
        # Policy first: a blocked write never reaches the approval queue.
        blocked = {c["id"]: r for c in calls if c["name"] in WRITE_NAMES
                   for r in [policy.check(c["name"], c["args"])] if r}
        writes = [c for c in calls if c["name"] in WRITE_NAMES and c["id"] not in blocked]
        approved = True
        if writes:
            # Pause here. Nothing has executed yet, so re-running this node on resume is safe.
            decision = interrupt({
                "question": "Approve these write actions?",
                "actions": [{"tool": c["name"], "args": c["args"],
                             **({"preview": PREVIEWS[c["name"]](c["args"])} if c["name"] in PREVIEWS else {})}
                            for c in writes],
            })
            approved = bool(decision.get("approve")) if isinstance(decision, dict) else bool(decision)

        out = []
        for c in calls:
            if c["id"] in blocked:
                result = f"BLOCKED by policy: {blocked[c['id']]}. Do not retry; recommend a manual fix instead."
            elif c["name"] not in TOOLS_BY_NAME:
                result = f"ERROR: tool {c['name']} is not available"
            elif c["name"] in WRITE_NAMES and not approved:
                result = "REJECTED by human reviewer. Do not retry; explain what you would have done."
            else:
                try:
                    result = TOOLS_BY_NAME[c["name"]].invoke(c["args"])
                except Exception as e:  # surface tool errors to the model instead of crashing the run
                    result = f"ERROR: {type(e).__name__}: {e}"
            out.append(ToolMessage(content=str(result), tool_call_id=c["id"], name=c["name"]))
        return {"messages": out}

    def route(state: MessagesState):
        return "tools" if state["messages"][-1].tool_calls else END

    g = StateGraph(MessagesState)
    g.add_node("agent", agent)
    g.add_node("tools", tools)
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", route, ["tools", END])
    g.add_edge("tools", "agent")
    return g.compile(checkpointer=checkpointer)
