"""Remediation runbooks: per incident kind, the standard fix the triage agent should propose - and when
NOT to act. Injected into the triage prompt, so proposals are consistent and reviewable here in Git,
while the agent still decides from the evidence (e.g. never restart a workload for a config error).

Risk tiers come from policy.risk(): LOW actions are auto-approved after a veto window (when enabled),
MEDIUM/HIGH wait for explicit approval.
"""
from app.rancher_tools import RESTARTABLE

RUNBOOKS = {
    "gitrepo_failing": (
        "If the GitRepo is Stalled or its last clone/poll failed for a transient reason (network timeout, "
        "temporary Git outage), call fleet_force_redeploy for that GitRepo [LOW risk: runs automatically after "
        "the veto window]. If the cause is wrong credentials, a missing branch/path or a bad repo URL, do NOT "
        "redeploy - describe the manual fix. DNS errors ('server misbehaving', 'no such host' from the cluster "
        "DNS service), or several GitRepos failing with network errors at once, point at the cluster's DNS or "
        "uplink, not at Fleet: say so and recommend checking CoreDNS in kube-system, the nodes' upstream "
        "resolvers and the route to the Git host; a redeploy only retries."),
    "bundle_not_ready": (
        "Find which resource keeps the bundle NotReady (get_fleet_status, then inspect that workload). If the "
        "workload fails transiently, propose the matching restart; if the Git content is wrong (bad image, bad "
        "values), do not redeploy - recommend the change to make in Git."),
    "system_pod_restarting": (
        f"If a Rancher/Fleet controller in {sorted(n for s in RESTARTABLE.values() for n in s)} is degraded NOW "
        "(not just restarted once and healthy since), propose restart_rancher_component [MEDIUM risk: needs "
        "approval]. One restart followed by stable running needs no action. Never touch the rancher server."),
    "system_pod_unhealthy": (
        "Check rancher_system_health and search_rancher_logs. For a stuck restartable controller propose "
        "restart_rancher_component [MEDIUM: needs approval]; otherwise recommend manual steps."),
    "workload_unhealthy": (
        "Read the failing pod's logs and events first (downstream_get_pod_logs, downstream_get_warning_events). Only for a "
        "TRANSIENT failure (lost dependency now back, OOM after a spike, stuck rollout) propose "
        "downstream_rollout_restart for the owning Deployment [LOW: runs after the veto window]. For "
        "configuration errors (missing env var/Secret, bad image, bad command) do NOT restart: recommend the "
        "fix for a human to apply (or, if you have mcp_patchKubernetesResource and know the correct value, "
        "propose it with the exact JSON patch [MEDIUM: needs approval]). Never create Secrets or credentials."),
    "cluster_unhealthy": (
        "No automatic remediation: Rancher cannot act on a disconnected cluster. Give concrete recovery steps "
        "(host/VM reachability, rke2/k3s service, cattle-cluster-agent logs, network path to Rancher)."),
    "node_not_ready": (
        "No automatic remediation. Recommend node checks (kubelet, disk/memory pressure, network) and whether "
        "to cordon/drain - a human decides."),
    "fleet_agent_stale": (
        "No automatic remediation. Check the cluster's fleet-agent and its connectivity to Rancher; recommend "
        "steps."),
}


def guidance(kind):
    return RUNBOOKS.get(kind, "No standard remediation for this incident type: investigate and recommend steps; "
                              "only call a write tool if the evidence clearly shows it will fix the problem.")
