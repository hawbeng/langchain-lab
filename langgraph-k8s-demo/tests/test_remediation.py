"""Tiered remediation with approve-by-timeout, through the real graph (scripted model, mocked K8s) and an
in-memory incident store. Covers: LOW -> auto_pending -> auto-executed; veto; MEDIUM waits; policy block
at execution time escalates; a claimed incident cannot be decided twice; Slack messages."""
import datetime as dt
import http.server
import json
import threading

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

import app.graph as g
from app import actions, monitor, notify, policy


class FakeStore:
    def __init__(self):
        self.rows, self.audit = {}, []
        self.recurred = 0

    def recurrences(self, fingerprint, days=7, exclude_id=None):
        return self.recurred

    def enabled(self):
        return False  # policy: no DB-backed cooldown/budget in unit tests

    def add(self, **kw):
        iid = len(self.rows) + 1
        self.rows[iid] = {"id": iid, "kind": "workload_unhealthy", "severity": "warning", "cluster": "harvester-01",
                          "title": "Deployment/web crash-looping", "evidence": {}, "status": "open", "summary": None,
                          "thread_id": None, "proposed_action": None, "risk": None, "auto_execute_at": None,
                          "auto_executed": False, "resolved_at": None, "fingerprint": "workload_unhealthy:c-1:demo/web", **kw}
        return iid

    def get(self, iid):
        return dict(self.rows[iid])

    def set_status(self, iid, status, **fields):
        self.rows[iid].update(status=status, **fields)

    def record_action(self, tool, args, decision, **kw):
        self.audit.append((tool, decision, kw.get("decided_by"), kw.get("result", "")))

    def claim(self, iid, statuses):
        r = self.rows[iid]
        if r["status"] in statuses and not r["resolved_at"]:
            r["status"] = "executing"
            return dict(r)
        return None

    def claim_due_auto(self):
        now = dt.datetime.now(dt.timezone.utc)
        due = [i for i, r in self.rows.items() if r["status"] == "auto_pending" and r["auto_execute_at"] <= now]
        return [self.claim(i, ("auto_pending",)) for i in due]


class Scripted:
    def __init__(self, script):
        self.script = list(script)

    def bind_tools(self, _tools):
        return self

    def invoke(self, _msgs):
        return self.script.pop(0)


PROPOSE = AIMessage("ROOT CAUSE: transient. RECOMMENDED FIX: restart.", tool_calls=[
    {"name": "restart_deployment", "args": {"namespace": "demo", "name": "web"}, "id": "w1"}])


@pytest.fixture
def env(monkeypatch):
    fs = FakeStore()
    for mod in (monitor, actions, policy):
        monkeypatch.setattr(mod, "store", fs)
    monkeypatch.setattr(policy, "AUTO_APPROVE", "low")
    monkeypatch.setattr(policy, "VETO_MINUTES", 10)
    sent = []
    monkeypatch.setattr(notify, "event", lambda kind, inc, note="": sent.append((kind, inc["id"])))
    graph = g.build_graph(checkpointer=InMemorySaver(), model=Scripted([PROPOSE, AIMessage("Restarted web.")]))
    return fs, graph, sent


def test_low_risk_is_scheduled_with_veto_window_then_auto_executed(env):
    fs, graph, sent = env
    iid = fs.add()
    monitor.triage(graph, iid)
    inc = fs.get(iid)
    assert inc["status"] == "auto_pending" and inc["risk"] == "low"
    assert inc["auto_execute_at"] > dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=9)
    assert monitor.execute_due(graph) == [], "nothing runs before the veto window expires"
    assert fs.audit == []

    fs.rows[iid]["auto_execute_at"] = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
    assert monitor.execute_due(graph) == [iid]
    inc = fs.get(iid)
    assert inc["status"] == "verifying" and inc["auto_executed"] is True
    tool, decision, by, result = fs.audit[0]
    assert (tool, decision) == ("restart_deployment", "approved") and by.startswith("auto") and "restarted" in result
    assert [k for k, _ in sent] == ["auto_scheduled", "auto_executed"]


def test_veto_stops_the_action(env):
    fs, graph, sent = env
    iid = fs.add()
    monitor.triage(graph, iid)
    inc = fs.claim(iid, ("awaiting_approval", "auto_pending"))
    monitor.execute(graph, inc, False, by="alice (veto)")
    assert fs.get(iid)["status"] == "triaged"
    assert fs.audit == [("restart_deployment", "rejected", "alice (veto)", fs.audit[0][3])]
    assert fs.audit[0][3].startswith("REJECTED")
    assert monitor.execute_due(graph) == []


def test_medium_risk_waits_for_explicit_approval(env, monkeypatch):
    fs, graph, sent = env
    monkeypatch.setattr(policy, "risk", lambda tool, args=None: "medium")
    iid = fs.add()
    monitor.triage(graph, iid)
    inc = fs.get(iid)
    assert inc["status"] == "awaiting_approval" and inc["risk"] == "medium" and inc["auto_execute_at"] is None
    assert sent == [("approval_required", iid)]


def test_auto_approve_off_means_everything_waits(env, monkeypatch):
    fs, graph, _ = env
    monkeypatch.setattr(policy, "AUTO_APPROVE", "off")
    iid = fs.add()
    monitor.triage(graph, iid)
    assert fs.get(iid)["status"] == "awaiting_approval"


def test_policy_block_at_execution_time_escalates(env, monkeypatch):
    fs, graph, sent = env
    iid = fs.add()
    monitor.triage(graph, iid)
    monkeypatch.setattr(policy, "MODE", "observe")   # kill switch flipped while the veto window was open
    fs.rows[iid]["auto_execute_at"] = dt.datetime.now(dt.timezone.utc)
    monitor.execute_due(graph)
    inc = fs.get(iid)
    assert inc["status"] == "escalated" and "blocked by policy" in inc["resolution"]
    assert "restarted" not in fs.audit[0][3]


def test_claim_is_exclusive(env):
    fs, graph, _ = env
    iid = fs.add()
    monitor.triage(graph, iid)
    assert fs.claim(iid, ("auto_pending",)) is not None
    assert fs.claim(iid, ("auto_pending", "awaiting_approval")) is None, "second decider must lose"


@pytest.mark.parametrize("tool,args,expected", [
    ("fleet_force_redeploy", {}, "low"), ("restart_deployment", {}, "low"),
    ("downstream_rollout_restart", {"kind": "deployment"}, "low"),
    ("downstream_rollout_restart", {"kind": "statefulset"}, "medium"),
    ("restart_rancher_component", {}, "medium"), ("mcp_patchKubernetesResource", {}, "medium"),
    ("mcp_scaleClusterNodePool", {}, "high"), ("mcp_createK3kCluster", {}, "high"), ("something_new", {}, "high")])
def test_risk_tiers(tool, args, expected):
    assert policy.risk(tool, args) == expected


def test_mixed_risk_proposal_is_not_auto_approved(monkeypatch):
    monkeypatch.setattr(policy, "AUTO_APPROVE", "low")
    acts = [{"tool": "fleet_force_redeploy", "args": {}}, {"tool": "restart_rancher_component", "args": {}}]
    assert policy.max_risk(acts) == "medium" and not policy.auto_approvable(acts)


def test_slack_message_and_post(monkeypatch):
    got = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            got.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.handle_request, daemon=True).start()
    monkeypatch.setattr(notify, "WEBHOOK", f"http://127.0.0.1:{srv.server_port}/hook")
    monkeypatch.setattr(notify, "DASHBOARD_URL", "http://dash")
    inc = {"id": 7, "severity": "warning", "risk": "low", "title": "GitRepo stalled", "cluster": "local",
           "summary": "ROOT CAUSE: clone timed out", "auto_execute_at": "2026-10-01 12:00:00+00",
           "proposed_action": {"actions": [{"tool": "fleet_force_redeploy", "args": {"gitrepo": "x"}}]}}
    text = notify.message("auto_scheduled", inc)
    assert "Auto-remediation scheduled" in text and "unless someone vetoes" in text
    assert "fleet_force_redeploy" in text and "http://dash/#incident-7" in text
    notify._post({"text": text})
    assert got and got[0]["text"] == text


def test_sweep_recovers_interrupted_work(monkeypatch):
    calls = {}

    class S:
        def try_lock(self, conn): return True
        def unlock(self, conn): pass
        def sweep_started(self): return 1
        def sweep_finished(self, *a, **k): calls["finished"] = k
        def recover_interrupted(self):
            return [5], [{"id": 6, "resolution": "execution was interrupted"}]
        def reconcile(self, findings): return [], []
        def tick_verifying(self, n): return []
        def list_incidents(self, h): return []

    class Pool:
        def connection(self):
            import contextlib
            return contextlib.nullcontext(object())

    sent = []
    monkeypatch.setattr(monitor, "store", S())
    monkeypatch.setattr(monitor.checks, "run_all", lambda: [])
    monkeypatch.setattr(notify, "event", lambda kind, inc, note="": sent.append((kind, inc["id"])))
    monitor.sweep(graph=None, pool=Pool())
    assert sent == [("escalated", 6)] and calls["finished"]["opened"] == 0


def test_proposal_without_written_analysis_gets_a_fallback_summary(env, monkeypatch):
    fs, _, _ = env
    bare = AIMessage("", tool_calls=[{"name": "restart_deployment", "args": {"namespace": "demo", "name": "web"},
                                      "id": "w2"}])
    graph = g.build_graph(checkpointer=InMemorySaver(), model=Scripted([bare]))
    iid = fs.add()
    monitor.triage(graph, iid)
    summary = fs.get(iid)["summary"]
    assert "DETECTED: Deployment/web crash-looping" in summary and "PROPOSED: restart_deployment" in summary


def test_recurring_problem_is_not_auto_approved(env):
    # aif-partner-blueprints was auto-redeployed 8 times in two weeks for the same DNS/network fault
    fs, graph, sent = env
    fs.recurred = 3
    iid = fs.add()
    monitor.triage(graph, iid)
    inc = fs.get(iid)
    assert inc["status"] == "awaiting_approval" and inc["risk"] == "low" and inc["auto_execute_at"] is None
    assert "NOT AUTO-APPROVED" in inc["summary"] and sent == [("approval_required", iid)]
