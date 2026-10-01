"""AI-ops monitor loop: detect (deterministic) -> dedupe (Postgres) -> triage (LLM agent, new
incidents only) -> propose remediation (approval-gated) -> verify on later sweeps.

One sweep at a time across replicas (Postgres advisory lock). LLM spend is bounded: only new
incidents are triaged, at most AIOPS_MAX_TRIAGE_PER_SWEEP per sweep; the rest wait for the next.

  AIOPS_SWEEP_SECONDS          interval between sweeps (300)
  AIOPS_MAX_TRIAGE_PER_SWEEP   LLM triages per sweep (3)
  AIOPS_VERIFY_SWEEPS          sweeps an approved fix gets to clear the condition before escalation (3)
"""
import json
import logging
import os

from langchain_core.messages import AIMessage, HumanMessage

from app import checks, store

log = logging.getLogger("aiops.monitor")
SWEEP_SECONDS = int(os.environ.get("AIOPS_SWEEP_SECONDS", "300"))
MAX_TRIAGE = int(os.environ.get("AIOPS_MAX_TRIAGE_PER_SWEEP", "3"))
VERIFY_SWEEPS = int(os.environ.get("AIOPS_VERIFY_SWEEPS", "3"))

TRIAGE_PROMPT = """AUTOMATED INCIDENT #{id} [{severity}] {kind}
Cluster: {cluster}
Detected: {title}
Detector evidence (JSON): {evidence}

You are the on-call AI-ops agent. Investigate with your tools (start from the evidence above; for
workloads inside a cluster prefer the Rancher MCP tools (mcp_inspectPod, mcp_getDeployment,
mcp_analyzeFleetResources, mcp_analyzeCluster, mcp_getNodeMetrics) when available, else the
downstream_* tools; for Rancher/Fleet state use the Rancher tools and mcp_listGitRepos/mcp_getBundle;
for cluster/machine problems use mcp_analyzeCluster / mcp_analyzeClusterMachines; for image or chart
questions consult SUSE Application Collection (appco_*) and prefer its supported images/charts).
Never create clusters or projects during triage - provisioning is only for explicit human requests.
Then reply with exactly these sections:
ROOT CAUSE: one or two sentences, citing tool output.
IMPACT: what is affected.
RECOMMENDED FIX: concrete steps.
If one of your write tools would safely fix it, call it now - it will wait for human approval.
If no tool can fix it (e.g. host down, missing configuration, network), do NOT call a write tool;
describe the manual fix instead. Be concise."""


def _text(m):
    return m.content if isinstance(m.content, str) else "".join(
        b.get("text", "") for b in m.content if isinstance(b, dict))


def config(thread_id, incident):
    return {"configurable": {"thread_id": thread_id},
            "metadata": {"thread_id": thread_id, "incident_id": incident["id"], "kind": incident["kind"]},
            "tags": ["aiops", f"incident-{incident['id']}", incident["kind"]]}


def triage(graph, incident_id):
    inc = store.get(incident_id)
    thread = f"incident-{inc['id']}"
    store.set_status(inc["id"], "triaging", thread_id=thread)
    cfg = config(thread, inc)
    prompt = TRIAGE_PROMPT.format(id=inc["id"], severity=inc["severity"], kind=inc["kind"],
                                  cluster=inc["cluster"] or "-", title=inc["title"],
                                  evidence=json.dumps(inc["evidence"], default=str)[:3000])
    try:
        result = graph.invoke({"messages": [HumanMessage(prompt)]}, cfg)
    except Exception as e:  # noqa: BLE001 - keep the incident, surface the failure
        log.exception("triage of incident %s failed", inc["id"])
        store.set_status(inc["id"], "open", summary=f"triage failed: {type(e).__name__}: {e}"[:2000])
        return
    snap = graph.get_state(cfg)
    summary = next((_text(m) for m in reversed(result["messages"]) if isinstance(m, AIMessage) and _text(m)), "")
    if snap.interrupts:
        store.set_status(inc["id"], "awaiting_approval", summary=summary or "(agent proposed an action)",
                         proposed_action=snap.interrupts[0].value)
    else:
        store.set_status(inc["id"], "triaged", summary=summary)


def sweep(graph, pool):
    """One monitor pass. Returns a stats dict, or None if another replica holds the lock."""
    with pool.connection() as lock_conn:
        if not store.try_lock(lock_conn):
            return None
        sid = store.sweep_started()
        stats = {"findings": 0, "opened": 0, "resolved": 0, "triaged": 0}
        try:
            findings = checks.run_all()
            new_ids, resolved = store.reconcile(findings)
            escalated = store.tick_verifying(VERIFY_SWEEPS)
            stats.update(findings=len(findings), opened=len(new_ids), resolved=resolved)
            # Triage new incidents first, then older ones still waiting (e.g. over last sweep's budget).
            pending = new_ids + [r["id"] for r in store.list_incidents(0)
                                 if r["status"] == "open" and r["id"] not in new_ids and not r["summary"]]
            for iid in pending[:MAX_TRIAGE]:
                triage(graph, iid)
                stats["triaged"] += 1
            if escalated:
                log.warning("escalated incidents (fix did not clear condition): %s", escalated)
            store.sweep_finished(sid, **stats)
            log.info("sweep %s: %s", sid, stats)
            return stats
        except Exception as e:  # noqa: BLE001
            log.exception("sweep failed")
            store.sweep_finished(sid, **stats, error=f"{type(e).__name__}: {e}"[:1000])
            raise
        finally:
            store.unlock(lock_conn)
