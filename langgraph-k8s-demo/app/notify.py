"""Approval and remediation notifications to Slack (incoming webhook). Approve/reject stays in the
authenticated dashboard; messages link to it.

  SLACK_WEBHOOK_URL   incoming-webhook URL (Secret agent-secrets); unset = notifications off
  DASHBOARD_URL       base URL people use to open the dashboard (e.g. via port-forward/ingress)

Posting never blocks or breaks the pilot: it runs on a daemon thread and failures are only logged.
"""
import json
import logging
import os
import threading
import urllib.request

log = logging.getLogger("aiops.notify")
WEBHOOK = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
DASHBOARD_URL = os.environ.get("DASHBOARD_URL", "").rstrip("/")

HEADLINES = {
    "approval_required": ":raised_hand: Approval needed",
    "auto_scheduled": ":hourglass_flowing_sand: Auto-remediation scheduled",
    "auto_executed": ":robot_face: Auto-remediation executed",
    "approved": ":white_check_mark: Remediation approved and executed",
    "rejected": ":no_entry: Remediation rejected",
    "escalated": ":rotating_light: Escalated - needs a human",
    "fixed": ":tada: Fixed",
    "incident": ":warning: New critical incident",
}


def enabled():
    return bool(WEBHOOK)


def _actions(inc):
    pa = inc.get("proposed_action") or {}
    return [f"`{a['tool']}({json.dumps(a.get('args', {}), sort_keys=True)})`" for a in pa.get("actions", [])]


def message(kind, inc, note=""):
    """Slack mrkdwn text for an incident event (pure; unit-tested)."""
    lines = [f"*{HEADLINES.get(kind, kind)}* - incident #{inc['id']} [{inc.get('severity', '?')}]"
             + (f" risk *{inc['risk']}*" if inc.get("risk") else ""),
             f"*{inc.get('title', '')}*  (cluster: {inc.get('cluster') or '-'})"]
    acts = _actions(inc)
    if acts:
        lines.append("Action: " + ", ".join(acts))
    if kind == "auto_scheduled" and inc.get("auto_execute_at"):
        lines.append(f"Runs automatically at *{inc['auto_execute_at']}* unless someone vetoes it.")
    summary = (inc.get("summary") or "").strip()
    if summary:
        lines.append("> " + summary[:400].replace("\n", "\n> "))
    if note:
        lines.append(note)
    if DASHBOARD_URL:
        lines.append(f"<{DASHBOARD_URL}/#incident-{inc['id']}|Open in the AI-ops dashboard>")
    return "\n".join(lines)


def _post(payload):
    try:
        req = urllib.request.Request(WEBHOOK, data=json.dumps(payload).encode(),
                                     headers={"content-type": "application/json"})
        urllib.request.urlopen(req, timeout=8).read()
    except Exception as e:  # noqa: BLE001 - notifications must never break remediation
        log.warning("Slack notification failed: %s", type(e).__name__)


def event(kind, inc, note=""):
    if not WEBHOOK or not inc:
        return
    threading.Thread(target=_post, args=({"text": message(kind, inc, note)},), daemon=True).start()
