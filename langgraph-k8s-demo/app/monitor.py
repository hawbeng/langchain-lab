"""AI-ops monitor loop: detect (deterministic) -> dedupe (Postgres) -> triage (LLM agent with remediation
runbooks, new incidents only) -> remediate with approvals -> verify on later sweeps.

Remediation (see policy.py for tiers, runbooks.py for per-incident guidance):
  - every action is policy-checked before it can be proposed, and again when it executes;
  - LOW risk (AIOPS_AUTO_APPROVE=low): status auto_pending; runs when the veto window (AIOPS_VETO_MINUTES)
    expires unless a human vetoes or approves first (execute_due, every AIOPS_EXECUTOR_SECONDS);
  - MEDIUM/HIGH: awaiting_approval until a human approves or rejects in the dashboard;
  - after execution: verifying -> resolved ("fixed ...") or escalated (no further automatic action);
  - Slack (notify.py) hears about approvals needed, scheduled/executed auto-actions, decisions,
    escalations and fixes.

One sweep at a time across replicas (Postgres advisory lock); executions are claimed row-by-row.
LLM spend is bounded: only new incidents are triaged, at most AIOPS_MAX_TRIAGE_PER_SWEEP per sweep.

  AIOPS_SWEEP_SECONDS          interval between sweeps (300)
  AIOPS_EXECUTOR_SECONDS       how often expired veto windows are executed (30)
  AIOPS_MAX_TRIAGE_PER_SWEEP   LLM triages per sweep (3)
  AIOPS_VERIFY_SWEEPS          sweeps a fix gets to clear the condition before escalation (3)
"""
import datetime as dt
import json
import logging
import os

from langchain_core.messages import HumanMessage

from app import actions, checks, notify, policy, runbooks, store

log = logging.getLogger("aiops.monitor")
SWEEP_SECONDS = int(os.environ.get("AIOPS_SWEEP_SECONDS", "300"))
EXECUTOR_SECONDS = int(os.environ.get("AIOPS_EXECUTOR_SECONDS", "30"))
MAX_TRIAGE = int(os.environ.get("AIOPS_MAX_TRIAGE_PER_SWEEP", "3"))
VERIFY_SWEEPS = int(os.environ.get("AIOPS_VERIFY_SWEEPS", "3"))
# A problem that keeps coming back is not fixed by repeating the same action: from this many earlier
# occurrences in RECUR_DAYS, even a LOW-risk action waits for a human instead of running after the veto window.
RECUR_LIMIT = int(os.environ.get("AIOPS_RECUR_LIMIT", "3"))
RECUR_DAYS = 7
# Tools never offered to automated triage (the prompt forbids them anyway; provisioning is for explicit human
# requests in chat). Their definitions alone were ~30% of every triage model call.
TRIAGE_EXCLUDE = frozenset({"mcp_createK3kCluster", "mcp_createCustomCluster", "mcp_createImportedCluster",
                            "mcp_createProject", "mcp_scaleClusterNodePool", "mcp_createKubernetesResource"})
# Rancher MCP tools are not offered to triage either: their generic schemas were 63% of every triage model call,
# and for the restricted aiops-responder identity they mostly return nothing. The native Rancher/downstream_*
# tools cover triage. Re-enable specific ones (e.g. "mcp_analyzeCluster") once they work for that identity.
TRIAGE_MCP_TOOLS = frozenset(s.strip() for s in os.environ.get("AIOPS_TRIAGE_MCP_TOOLS", "").split(",") if s.strip())


def triage_exclude(tool_names):
    """Names of the tools the triage graph must not offer, given every tool the agent has."""
    return TRIAGE_EXCLUDE | {n for n in tool_names if n.startswith("mcp_") and n not in TRIAGE_MCP_TOOLS}


TRIAGE_PROMPT = """AUTOMATED INCIDENT #{id} [{severity}] {kind}
Cluster: {cluster}
Detected: {title}
Detector evidence (JSON): {evidence}

RUNBOOK for {kind}: {runbook}
{history}
You are the on-call AI-ops agent. Investigate with your tools (start from the evidence above; for
workloads inside a cluster use the downstream_* tools - read the failing pod's logs; for Rancher, Fleet
and cluster state use the Rancher tools (get_cluster_details, get_fleet_status, rancher_system_health,
search_rancher_logs); for image or chart questions consult SUSE Application Collection (appco_*) and
prefer its supported images/charts). Only call tools you have been given.
Never create clusters or projects during triage - provisioning is only for explicit human requests.
Then reply with exactly these sections:
ROOT CAUSE: one or two sentences, citing tool output.
IMPACT: what is affected.
RECOMMENDED FIX: concrete steps.
Follow the runbook: if it says a write tool would safely fix this AND the evidence agrees, write the three
sections FIRST and call the write tool in the same reply - the approver reads your sections to decide.
The platform applies approvals (low-risk actions run after a veto window, others wait for a human).
If no tool can fix it (host down, missing configuration, network), do NOT call a write tool;
describe the manual fix instead. Be concise."""


def config(thread_id, incident):
    return {"configurable": {"thread_id": thread_id},
            "metadata": {"thread_id": thread_id, "incident_id": incident["id"], "kind": incident["kind"]},
            "tags": ["aiops", f"incident-{incident['id']}", incident["kind"]]}


def triage(graph, incident_id):
    inc = store.get(incident_id)
    thread = f"incident-{inc['id']}"
    store.set_status(inc["id"], "triaging", thread_id=thread)
    cfg = config(thread, inc)
    recurred = store.recurrences(inc["fingerprint"], RECUR_DAYS, exclude_id=inc["id"])
    history = (f"HISTORY: this exact problem was opened {recurred} other time(s) in the last {RECUR_DAYS} days. "
               "A recurring problem has an underlying cause (e.g. DNS, network, capacity): name it in ROOT CAUSE "
               "and recommend fixing that.\n" if recurred else "")
    prompt = TRIAGE_PROMPT.format(id=inc["id"], severity=inc["severity"], kind=inc["kind"],
                                  cluster=inc["cluster"] or "-", title=inc["title"],
                                  evidence=json.dumps(inc["evidence"], default=str)[:3000],
                                  runbook=runbooks.guidance(inc["kind"]), history=history)
    try:
        result = graph.invoke({"messages": [HumanMessage(prompt)]}, cfg)
    except Exception as e:  # noqa: BLE001 - keep the incident, surface the failure
        log.exception("triage of incident %s failed", inc["id"])
        store.set_status(inc["id"], "open", summary=f"triage failed: {type(e).__name__}: {e}"[:2000])
        return
    snap = graph.get_state(cfg)
    summary = actions.final_answer(result)
    if not snap.interrupts:
        store.set_status(inc["id"], "triaged", summary=summary)
        if inc["severity"] == "critical":
            notify.event("incident", store.get(inc["id"]))
        return
    proposal = snap.interrupts[0].value
    acts = proposal.get("actions", [])
    risk = policy.max_risk(acts)
    if not summary.strip():  # the model called the tool without writing its analysis: keep approvers informed
        proposed = ", ".join(f"{a['tool']}({json.dumps(a.get('args', {}), sort_keys=True)})" for a in acts)
        summary = "\n".join([
            f"DETECTED: {inc['title']}",
            f"PROPOSED: {proposed}",
            f"(The agent gave no written root cause; check the evidence and the LangSmith trace "
            f"incident-{inc['id']} before approving.)"])
    auto = policy.auto_approvable(acts)
    if auto and recurred >= RECUR_LIMIT:
        auto = False
        summary += (f"\n\nNOT AUTO-APPROVED: this problem recurred {recurred} times in {RECUR_DAYS} days - repeating "
                    "the same fix is not solving it. Approve only as a stop-gap; fix the underlying cause.")
    if auto:
        at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=policy.VETO_MINUTES)
        store.set_status(inc["id"], "auto_pending", summary=summary, proposed_action=proposal, risk=risk,
                         auto_execute_at=at)
        notify.event("auto_scheduled", store.get(inc["id"]))
    else:
        store.set_status(inc["id"], "awaiting_approval", summary=summary, proposed_action=proposal, risk=risk)
        notify.event("approval_required", store.get(inc["id"]))


def execute(graph, inc, approve, by):
    """Run (or reject) the actions an incident is waiting on. The caller must have claimed the incident
    (status 'executing'). Returns the updated incident row."""
    cfg = config(inc["thread_id"], inc)
    try:
        result, _, _, blocked = actions.resume_and_audit(graph, cfg, approve, by=by, incident_id=inc["id"])
    except Exception as e:  # noqa: BLE001 - never leave an incident stuck in 'executing'
        log.exception("executing incident %s failed", inc["id"])
        store.set_status(inc["id"], "escalated", resolution=f"remediation failed to run: {type(e).__name__}: {e}"[:500])
        row = store.get(inc["id"])
        notify.event("escalated", row)
        return row
    final = actions.final_answer(result)
    if not approve:
        store.set_status(inc["id"], "triaged", summary=f"{inc['summary']}\n\nREJECTED by {by}: {final}")
        row = store.get(inc["id"])
        notify.event("rejected", row, f"Rejected by {by}.")
        return row
    if blocked:  # policy changed its mind at execution time (cooldown, budget, mode): nothing ran
        store.set_status(inc["id"], "escalated", summary=f"{inc['summary']}\n\nNOT EXECUTED: {final}",
                         resolution=f"blocked by policy at execution time: {', '.join(blocked)}")
        row = store.get(inc["id"])
        notify.event("escalated", row)
        return row
    auto = by.startswith("auto")
    store.set_status(inc["id"], "verifying", summary=f"{inc['summary']}\n\nAFTER {'AUTO-' if auto else ''}APPROVAL "
                     f"({by}): {final}", verify_sweeps=0, auto_executed=auto,
                     action_at=dt.datetime.now(dt.timezone.utc))
    row = store.get(inc["id"])
    notify.event("auto_executed" if auto else "approved", row, f"Decided by {by}; verifying on the next sweeps.")
    return row


def execute_due(graph):
    """Execute every LOW-risk action whose veto window expired without a human decision."""
    done = []
    for inc in store.claim_due_auto():
        done.append(execute(graph, inc, True, by=f"auto (no veto within {policy.VETO_MINUTES}m)")["id"])
    return done


def sweep(graph, pool):
    """One monitor pass. Returns a stats dict, or None if another replica holds the lock."""
    with pool.connection() as lock_conn:
        if not store.try_lock(lock_conn):
            return None
        sid = store.sweep_started()
        stats = {"findings": 0, "opened": 0, "resolved": 0, "triaged": 0}
        try:
            retriage, interrupted = store.recover_interrupted()
            if retriage or interrupted:
                log.warning("recovered interrupted work: re-triage %s, escalated %s", retriage,
                            [r["id"] for r in interrupted])
            for r in interrupted:
                notify.event("escalated", r, r.get("resolution") or "")
            findings = checks.run_all()
            new_ids, resolved = store.reconcile(findings)
            escalated = store.tick_verifying(VERIFY_SWEEPS)
            stats.update(findings=len(findings), opened=len(new_ids), resolved=len(resolved))
            for r in resolved:
                if (r.get("resolution") or "").startswith("fixed"):
                    notify.event("fixed", r, r["resolution"])
            for r in escalated:
                notify.event("escalated", r, r.get("resolution") or "")
            # Triage new incidents first, then older ones still waiting (e.g. over last sweep's budget).
            pending = new_ids + [r["id"] for r in store.list_incidents(0)
                                 if r["status"] == "open" and r["id"] not in new_ids and not r["summary"]]
            for iid in pending[:MAX_TRIAGE]:
                triage(graph, iid)
                stats["triaged"] += 1
            store.sweep_finished(sid, **stats)
            log.info("sweep %s: %s", sid, stats)
            return stats
        except Exception as e:  # noqa: BLE001
            log.exception("sweep failed")
            store.sweep_finished(sid, **stats, error=f"{type(e).__name__}: {e}"[:1000])
            raise
        finally:
            store.unlock(lock_conn)
