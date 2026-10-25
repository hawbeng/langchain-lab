"""Shared plumbing for MCP-backed toolsets (Rancher MCP server, SUSE Application Collection).

- Loads one MCP server with langchain-mcp-adapters (streamable HTTP + custom headers).
- Wraps each async MCP tool as a sync LangChain tool (the graph runs sync), with a name prefix,
  a per-call guard, and compacted, size-capped output.
- Isolates failures: a server that is down at startup yields no tools instead of breaking the agent.
"""
import asyncio
import concurrent.futures
import json
import logging

from langchain_core.tools import StructuredTool

log = logging.getLogger("aiops.mcp")
MAX_CHARS = 3000  # per MCP result: the whole history is re-sent on every model call
EMPTY = ("ERROR: the MCP server returned no data (it reports permission and TLS failures this way). "
         "Do not retry it; use the Rancher or downstream_* tools instead.")
_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp")


def run(coro, timeout=120):
    """Run a coroutine from sync code, even when called inside a running event loop."""
    return _pool.submit(asyncio.run, coro).result(timeout=timeout)


def load_server(name, url, headers):
    """{tool name: MCP tool} for one server, or {} if it cannot be reached."""
    from langchain_mcp_adapters.client import MultiServerMCPClient

    client = MultiServerMCPClient({name: {"transport": "streamable_http", "url": url, "headers": headers}})
    try:
        tools = run(client.get_tools())
    except Exception as e:  # noqa: BLE001 - degrade instead of failing startup
        log.warning("MCP server %s unavailable at %s (%s); continuing without it", name, url, e)
        return {}
    log.info("MCP server %s: %d tools from %s", name, len(tools), url)
    return {t.name: t for t in tools}


def _prune(o):
    """Drop noise that burns context: managedFields, last-applied, long annotation values."""
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if k in ("managedFields", "kubectl.kubernetes.io/last-applied-configuration"):
                continue
            if k == "annotations" and isinstance(v, dict):
                v = {ak: av for ak, av in v.items() if len(str(av)) <= 200}
            out[k] = _prune(v)
        return out
    if isinstance(o, list):
        return [_prune(x) for x in o]
    return o


def text(out):
    if isinstance(out, tuple):  # (content, artifact)
        out = out[0]
    if isinstance(out, list):
        out = "\n".join(b.get("text", "") if isinstance(b, dict) else str(getattr(b, "text", b)) for b in out)
    out = out if isinstance(out, str) else json.dumps(out, default=str)
    try:  # Rancher MCP returns {"llm": [...], "uiContext": ...}: keep the model-facing part, compacted
        data = json.loads(out)
        data = data.get("llm", data) if isinstance(data, dict) else data
        out = json.dumps(_prune(data), separators=(",", ":"), default=str)
    except ValueError:
        pass
    if out.strip() in ("", '""', "null", "[]", "{}"):
        return EMPTY
    return out if len(out) <= MAX_CHARS else out[:MAX_CHARS] + f"\n... truncated ({len(out)} chars)"


def wrap(t, name, note, guard=None):
    """Sync LangChain tool around an async MCP tool. `guard(args)` may raise to refuse a call."""
    def call(**kwargs):
        if guard:
            guard(kwargs)
        return text(run(t.ainvoke(kwargs)))

    return StructuredTool(name=name, description=f"{(t.description or '').strip()} {note}".strip(),
                          args_schema=t.args_schema, func=call)
