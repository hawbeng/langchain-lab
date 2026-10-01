# LangGraph cluster-ops agent on RKE2 / Harvester

A small, production-shaped LangGraph agent running on my own SUSE lab cluster. It diagnoses
Kubernetes workloads with read-only tools, **pauses for human approval** before any write,
persists every step to a **Postgres checkpointer** (so a paused approval survives the pod
being killed), traces to **LangSmith**, and has a **LangSmith eval** for tool selection and
approval gating.

```
 user ──HTTP──> FastAPI ──> LangGraph StateGraph ──> Postgres (checkpoints, per thread_id)
                                │   agent ⇄ tools
                                │         └─ write tool? → interrupt() → wait for /resume
                                ├─> LLM API (OpenAI / Anthropic / self-hosted vLLM)
                                ├─> kube-apiserver (ServiceAccount: read demo ns + patch deployments)
                                └─> LangSmith (traces, datasets, experiments)
```

| Path | What it is |
|---|---|
| `app/graph.py` | Explicit `StateGraph`: agent node, tools node with `interrupt()` on write tools |
| `app/checks.py`, `app/monitor.py`, `app/store.py`, `app/policy.py`, `app/dashboard.html` | AI-ops pilot: detectors, sweep/triage loop, incident store + audit, guardrails, UI (see Pilot) |
| `app/mcp_common.py`, `app/mcp_tools.py`, `app/appco_tools.py` | MCP servers behind Rancher's AI agents (Rancher, Fleet, Provisioning, Application Collection) via langchain-mcp-adapters |
| `app/downstream_tools.py` | Drill into workloads inside managed clusters via Rancher's proxy (restricted user token) |
| `app/toolsets.py` | Picks tools via `TOOLSETS` (`k8s` default, `rancher`); same graph for both |
| `app/rancher_tools.py` | Rancher Manager AI-ops tools (see below) |
| `app/k8s_tools.py` | `list_nodes`, `list_pods`, `get_warning_events`, `get_pod_logs` (read, secrets redacted) · `restart_deployment` (write) |
| `app/server.py` | FastAPI: `/chat`, `/resume`, `/threads/{id}`, `PostgresSaver` with a connection pool |
| `k8s/` | Namespaces + demo workloads (one deliberately crash-looping), RBAC, Postgres, agent, NetworkPolicies |
| `evals/run_eval.py` | 6-example dataset, 4 code evaluators (incl. root cause found), runs as a LangSmith experiment |
| `scripts/deploy.sh` | One-shot deploy; secrets come from env vars, never files |
| `scripts/demo.sh` | Step-by-step interview demo, including killing the pod mid-approval |
| `tests_offline.py` | No-cluster, no-LLM test of routing, interrupt and restart-resume against real Postgres |

---

## Run it (≈20 min)

**Prereqs on your laptop:** `kubectl`, `curl`, `openssl`, Python 3.11+ (for the eval), `jq` optional.
The cluster needs outbound HTTPS to Docker Hub, PyPI, your LLM API and LangSmith.

```bash
# 1. Point at the cluster
export KUBECONFIG=~/path/to/harvester-01.yaml
kubectl get nodes

# 2. Keys (use a LangSmith key from smith.langchain.com → Settings → API Keys)
export MODEL=openai:gpt-4.1-mini          # or anthropic:claude-sonnet-4-5
export OPENAI_API_KEY=sk-...              # or ANTHROPIC_API_KEY=...
export LANGSMITH_API_KEY=lsv2_...
export LANGSMITH_PROJECT=k8s-agent-demo

# 3. Deploy
./scripts/deploy.sh

# 4. Walk through the demo (manages its own port-forward)
./scripts/demo.sh

# 5. Eval (in another terminal, with a port-forward running)
kubectl -n agent-demo port-forward svc/cluster-ops-agent 8000:80 &
pip install httpx langsmith
python evals/run_eval.py --local   # quick sanity check
python evals/run_eval.py           # LangSmith experiment → open it in the UI
```

Self-hosted model instead of an API: `export MODEL=openai:<served-model> OPENAI_BASE_URL=http://vllm.<ns>.svc:8000/v1 OPENAI_API_KEY=dummy`
and add an egress rule to that service in `k8s/40-networkpolicy.yaml`.

Tear down: `kubectl delete ns agent-demo demo && kubectl delete clusterrole,clusterrolebinding cluster-ops-agent-nodes-read`

---

## Rancher Manager AI ops (TOOLSETS=rancher)

The same graph, deployed into Rancher's **local** cluster with a different toolset, becomes a
fleet-wide operations assistant. Rancher stores every downstream cluster's state as Kubernetes
resources there, so the agent sees the whole estate with **no Rancher user token and no secrets**.

| Tool | Reads | Answers |
|---|---|---|
| `list_managed_clusters` | `clusters.management.cattle.io` + Fleet agents | Which clusters are unhealthy, capacity, stale Fleet agents |
| `get_cluster_details` | management + provisioning conditions | *Why* a cluster is down, since when |
| `list_cluster_nodes` | `nodes.management.cattle.io` | Node roles/readiness (last-known if disconnected) |
| `get_fleet_status` | GitRepos, bundles, Fleet clusters | GitOps health; flags STALE agents (no check-in for 35 min) whose "ready" can't be trusted |
| `rancher_system_health` | server-version, `cattle-*` pods | Is Rancher itself healthy; restart reasons |
| `search_rancher_logs` | Rancher server logs | Evidence; repeats collapsed (9k lines -> 3), secrets redacted |
| `fleet_force_redeploy` **(write)** | patch GitRepo `forceSyncGeneration` | Approval-gated re-sync |

```bash
export KUBECONFIG=~/.kube/rancher-local.yaml     # Rancher "local" cluster kubeconfig
./scripts/deploy-rancher.sh                      # ns rancher-aiops, least-privilege RBAC, Postgres, agent
./scripts/demo-rancher.sh                        # 7 steps: fleet health -> root cause -> stale GitOps -> ...
EVAL_SUITE=rancher AGENT_URL=http://127.0.0.1:8001 AGENT_TOKEN=<dashboard token> python evals/run_eval.py   # port-forward 8001
```

RBAC (`k8s/rancher/10-rbac.yaml`), verified from inside the pod with its own token: allowed to read
Rancher/Fleet objects, the `server-version` setting only, `cattle-*` pods, Rancher logs, and patch
GitRepos in `fleet-*`; **denied** secrets, Rancher tokens/users, cluster registration tokens, other
settings, `kube-system`, and any delete/create.

> Through Rancher's `/k8s/clusters/local` proxy, `kubectl auth can-i --as=system:serviceaccount:...`
> reports **your** permissions, not the ServiceAccount's. Test from inside the pod instead.

Production notes: run it on a dedicated ops cluster rather than Rancher's local cluster; per-cluster
drill-down (workloads inside a downstream cluster) would add a scoped identity per cluster, e.g. one
agent per cluster behind a supervisor.
Tear down (RoleBindings in `cattle-*`/`fleet-*` go with `kubectl delete -f`):
`kubectl delete -f k8s/rancher/10-rbac.yaml` (also removes the namespace, Postgres and agent).

## Pilot: agentic AI ops for the Rancher lab (monitor -> triage -> propose -> approve -> verify)

The Rancher deployment runs as a **pilot**: it watches the estate on its own, opens incidents,
has the agent investigate them, and proposes fixes that wait for a human. Mode: **propose + approve**.

```
every 5 min   checks.py (deterministic, no LLM)  --findings-->  store.py (Postgres, dedupe by fingerprint)
                                                                   | new incident only (max 3 per sweep)
                                                                   v
              monitor.triage: agent thread incident-<id>: ROOT CAUSE / IMPACT / RECOMMENDED FIX
                                                                   | write tool called?
                                   policy.py: allowlist, protected ns, cooldown, hourly budget
                                                                   v
              dashboard: awaiting_approval --approve--> verifying --condition clears--> resolved
                                          \--reject--> triaged      \--3 sweeps still failing--> escalated
```

| Detector (`app/checks.py`) | Severity | Notes |
|---|---|---|
| `cluster_unhealthy` | critical | Ready/Connected false; suppresses symptoms (stale Fleet, nodes) of that cluster |
| `node_not_ready` | critical | connected clusters only |
| `fleet_agent_stale` | warning | connected cluster whose Fleet agent missed two check-ins (35 min) |
| `gitrepo_failing` / `bundle_not_ready` | warning | Fleet GitRepo not Ready/Stalled; bundle not ready everywhere |
| `system_pod_unhealthy` / `system_pod_restarting` | critical / warning | Rancher + Fleet controllers; restart = last 15 min, auto-resolves |
| `workload_unhealthy` | warning | downstream toolset only: CrashLoop/ImagePull/config errors/Pending>10m, per workload |

| Remediation (all approval-gated) | Scope |
|---|---|
| `fleet_force_redeploy` | GitRepos in `fleet-*` |
| `restart_rancher_component` | `rancher-webhook`, `system-upgrade-controller`, `fleet-controller`, `gitjob`, `helmops` (RBAC `resourceNames`; never the Rancher server) |
| `downstream_rollout_restart` | Deployments/StatefulSets/DaemonSets in app namespaces; policy refuses `kube-*`, `cattle-*`, `fleet-*`, `harvester-*`, `longhorn-system`, `cert-manager` |

Guardrails (`app/policy.py`), checked **before** a write can reach the approval queue, each block audited:
`AIOPS_MODE=observe` (no write tools offered at all) | allowlist | protected namespaces |
30 min cooldown per identical action | 5 approved actions/hour. Every approve/reject/block is in
`aiops_actions` with who, when, tool, args and result.

### Dashboard access and authentication

- **URL**: `https://aiops.hb.lab` via the same NGINX ingress/VIP as `rancher.hb.lab` (`k8s/rancher/40-ingress.yaml`);
  create the DNS A record `aiops.hb.lab -> 192.168.6.20`. TLS is a self-signed cert-manager certificate (browser
  warning once); replace the Issuer to use your CA. Slack links use `DASHBOARD_URL` (`fleet/render.yaml`).
- **Auth** (`app/auth.py`, pilot only - active when `DASHBOARD_TOKEN` is set): every route except `/healthz` and
  `/login` needs the session cookie from `/login` (HttpOnly, SameSite=Strict, Secure over HTTPS, 12 h) or header
  `X-AIOps-Token`. Cookie-authenticated POSTs must be same-origin. This also protects `/chat` and `/resume`, which
  could otherwise approve a paused write. `demo-rancher.sh` and the eval send the token; the demo agent is open.

### Automatic remediation with approvals (tiered, approve-by-timeout)

```
new incident -> triage with the incident's RUNBOOK (app/runbooks.py) -> agent proposes a fix (or explains why none)
   -> policy.check (allowlist, protected ns, kinds, cooldown, budget) -> risk tier (policy.risk)
      LOW    -> auto_pending: runs at the veto deadline (AIOPS_VETO_MINUTES, 10) unless vetoed;  [Approve now] [Veto]
      MEDIUM -> awaiting_approval (human)          HIGH -> awaiting_approval (human)
   -> executing (atomic claim: a human and the timer can never both act) -> policy re-checked at execution
   -> verifying -> resolved ("fixed by automatic remediation" / "fixed after approved remediation")
               -> escalated after 3 sweeps still failing (no further automatic action)
```

| Tier | Actions |
|---|---|
| LOW (auto after veto window) | `fleet_force_redeploy`, `restart_deployment`, `downstream_rollout_restart` of a Deployment (app namespaces only) |
| MEDIUM (approval) | `restart_rancher_component`, `mcp_patchKubernetesResource`, rollout restart of StatefulSet/DaemonSet |
| HIGH (approval) | `mcp_createKubernetesResource`, `mcp_createProject`, node-pool scaling, cluster provisioning, anything unclassified |

- Runbooks keep proposals consistent and say when **not** to act (e.g. never restart for a config error; no
  automatic action for a disconnected cluster or NotReady node).
- `AIOPS_AUTO_APPROVE=off` makes every action wait for a human; `AIOPS_MODE=observe` disables remediation.
  If the kill switch flips during a veto window, the action is blocked at execution and the incident escalates.
- **Slack** (`app/notify.py`): approval needed, auto-action scheduled (with deadline), auto-executed, approved/
  rejected/vetoed, escalated, fixed - each with a link to `DASHBOARD_URL/#incident-<id>` (deep-links open the
  card). Add the incoming-webhook URL: `echo 'SLACK_WEBHOOK_URL=https://hooks.slack.com/...' >> .env &&
  ./scripts/bootstrap-fleet-secrets.sh rancher-aiops`. Approve/veto stays in the token-protected dashboard.
- Every decision (human, `auto (no veto within 10m)`, or policy block) is in the audit log.

### Operate it
```bash
export KUBECONFIG=~/.kube/rancher-local.yaml
./scripts/deploy-rancher.sh                                   # monitor on, mode=propose
# dashboard: https://aiops.hb.lab (ingress; DNS A record -> 192.168.6.20), or port-forward:
kubectl -n rancher-aiops port-forward svc/cluster-ops-agent 8001:80   # http://127.0.0.1:8001/
kubectl -n rancher-aiops get secret agent-llm -o jsonpath='{.data.DASHBOARD_TOKEN}' | base64 --decode
kubectl -n rancher-aiops logs deploy/cluster-ops-agent -c agent | grep aiops   # sweep log
AIOPS_MODE=observe ./scripts/deploy-rancher.sh                # kill switch: no remediation at all
```
LangSmith: every triage is traced with tags `aiops`, `incident-<id>` and the incident kind.

### Enable downstream drill-down (restricted Rancher user - you create it)
1. `k8s/rancher/20-roletemplate.yaml` (applied by the deploy script) adds the cluster role **AIOps Responder**.
2. Rancher UI -> Users & Authentication -> Create user `aiops-responder` (Global role: **User-Base** only).
3. For each cluster to watch: Cluster Management -> cluster -> Members -> Add `aiops-responder` as **AIOps Responder**.
4. Log in as `aiops-responder` -> Account & API Keys -> Create key (no scope, set an expiry) -> copy the bearer token.
5. `echo 'AIOPS_RANCHER_TOKEN=token-xxxxx:yyyy' >> .env && ./scripts/deploy-rancher.sh` -> toolsets become `rancher,downstream`.
The agent then sees only what that user is bound to, cluster by cluster; Rancher enforces it.

### MCP integration: Rancher, Fleet, Cluster Provisioning, SUSE Application Collection

The pilot reuses the MCP servers behind Rancher's built-in AI agents (`AIAgentConfig` in
`cattle-ai-agent-system`), loaded with `langchain-mcp-adapters` (`app/mcp_common.py`). Each server
loads independently; one that is down yields no tools and the agent falls back to its built-in tools.

| Rancher agent | Server | Our toolset | Tools exposed (writes in bold - all approval-gated) |
|---|---|---|---|
| Rancher | `rancher-mcp-server` (rancher-ai-mcp) | `rancher_mcp` group `rancher` | listClusters, get/listKubernetesResource(s), inspectPod, getDeployment, getNodeMetrics, getResourceUsage, getClusterImages, list/getProject, **createKubernetesResource**, **patchKubernetesResource**, **createProject** |
| Fleet | same server | group `fleet` | listGitRepos, getGitRepo, getBundle, analyzeFleetResources |
| Cluster Provisioning | same server | group `provisioning` | analyzeCluster(Machines), getClusterMachine, listSupportedKubernetesVersions, listK3kClusters, **createImportedCluster**, **createCustomCluster**, **createK3kCluster**, **scaleClusterNodePool** |
| SUSE Application Collection | `https://mcp.apps.rancher.io` | `appco` | search_applications, get_application_details, get_helm_chart_documentation, get_container_image_documentation (read-only allowlist) |

- **Groups** like Rancher's `AIAgentConfig.toolSet`: `RANCHER_MCP_TOOLSETS=rancher,fleet,provisioning`. Tools are
  `mcp_<name>` / `appco_<name>`.
- **Every** MCP write pauses for approval (Rancher's own config gates only some - e.g. not createCustomCluster),
  and the server's `<tool>Plan` dry-run is attached to the request (dashboard: "DRY-RUN PREVIEW"). Plan tools
  are not offered to the model. A preview can also expose an impossible action before approval
  (e.g. "cluster-01 has no Node Pools, cannot scale").
- **Policy** (`app/policy.py`): create/patch only namespaced resources outside platform namespaces and never
  Secrets/ServiceAccounts/RBAC/webhooks/CRDs/NetworkPolicies; node pools never to 0 and at most 2 nodes per
  action; cluster/project creation allowed only via approval and counted in the hourly budget. The triage
  prompt forbids provisioning during automatic triage.
- **Identity**: Rancher MCP calls carry `R_token` (restricted `aiops-responder` user) + `R_url`, so Rancher
  RBAC decides what actually succeeds; enabled with `AIOPS_RANCHER_TOKEN`. Secret kinds are refused in the
  wrapper too. Application Collection uses the credentials already configured for Rancher's AppCo agent:
  `deploy-rancher.sh` copies that Secret to `rancher-aiops/appco-mcp-auth` (values never printed) and the
  pod reads it via `envFrom` with prefix `APPCO_`; it needs no Rancher token, so it is live today.
- **Tool budget**: with Rancher MCP live, overlapping downstream read tools are dropped (36 tools total).
- Lab finding: `analyzeFleetResources` fails with `x509: unknown authority` (the MCP server does not trust
  this Rancher's private CA for that call); the agent falls back to `get_fleet_status`.
- Evals: `EVAL_SUITE=appco` (2 cases). `GET /api/status` lists the tools actually loaded.

### Known pilot limits
No SSO on the dashboard (shared token, reach via port-forward) | code via ConfigMap + pip at start
(build an image for production) | single agent replica (the sweep lock already supports more) |
host-level problems (e.g. a powered-off node) are diagnosed, not fixed | detectors are rule-based -
new failure modes need a new detector (or the agent's free-form chat).

## Mac overlay: local model on Apple Silicon (k3s + Ollama + LiteLLM)

Same agent, manifests and eval; the model runs natively on macOS (Metal GPU, unified memory)
behind a LiteLLM gateway in k3s. k3s on a Mac runs in a Linux VM that cannot use the GPU, so
inference stays on the host and everything else runs in the cluster - the AI Factory shape in
miniature: GPU inference tier, governed gateway, agents on Kubernetes.

```
 agent (agent-demo) --4000--> LiteLLM (llm) --11434--> Ollama on macOS (qwen3 etc.)
   no route to Ollama or        keys, aliases,  \--443--> Gemini (optional ops-agent-cloud alias)
   any model API directly       NetworkPolicy pinned to the host IP
```

```bash
# on the Mac, once
brew install ollama
OLLAMA_HOST=0.0.0.0:11434 OLLAMA_CONTEXT_LENGTH=32768 OLLAMA_KEEP_ALIVE=-1 ollama serve   # own terminal
ollama pull qwen3:30b-a3b
cp .env.mac.example .env.mac          # set LANGSMITH_*, optional LITELLM_GOOGLE_API_KEY
chmod +x scripts/*.sh

./scripts/mac-check.sh                # host: listening on 0.0.0.0, model pulled, tool call works
./scripts/mac-up.sh                   # k3s: find host, LiteLLM + NetworkPolicy, gateway tool-call test, agent
ENV_FILE=.env.mac ./scripts/demo.sh
./scripts/mac-compare.sh              # same eval via ops-agent (local) and ops-agent-cloud (Gemini)
```

| File | Purpose |
|---|---|
| `k8s/mac/50-litellm.yaml` | ns `llm`, LiteLLM Deployment (pinned, multi-arch), selector-less `ollama-host` Service |
| `k8s/mac/60-agent-to-llm-networkpolicy.yaml` | Agent may reach the gateway on 4000 (additive to `40-networkpolicy.yaml`) |
| `scripts/mac-up.sh` | Renders the host EndpointSlice, LiteLLM config/secret and host-pinned NetworkPolicies |
| `.env.mac.example` | Model, gateway URL, `/no_think` for Qwen3, optional cloud alias, separate LangSmith project |

Notes: the Google key (if any) lives only in the gateway, never in the agent. Ollama has no
auth - it listens on your LAN, so keep the macOS firewall on. `caffeinate -dimsu` during a demo.
Tear down: `kubectl delete ns llm agent-demo demo`.

## What the demo shows (and what to say)

| Demo step | What happens | Talking point |
|---|---|---|
| 1. "Anything unhealthy in demo? Find the root cause." | Agent chooses `list_pods` / `get_warning_events` / `get_pod_logs`, finds `payments-api` crash-looping on `FATAL: DB_PASSWORD not set` | Tool calling; the graph loops agent ⇄ tools until it has the root cause. Log access is its own RBAC grant (`pods/log`, demo ns only) because logs can hold secrets |
| 2. "List pods in kube-system" | Tool returns 403, agent reports it can't see that namespace | **Guardrails live in the platform, not the prompt.** RBAC is the real boundary |
| 3. "Restart payments-api" | Run stops with `awaiting_approval` | `interrupt()` = human-in-the-loop; nothing executes before approval, so re-running the node on resume is safe |
| 4. Delete the agent pod | New pod comes up | Agents are long-running and stateful; the process is disposable, the state isn't |
| 5. `GET /threads/{id}` on the new pod | Full history + pending approval still there | Postgres checkpointer writes after every super-step, keyed by `thread_id` |
| 6. Approve | Graph resumes at the interrupt, runs the restart, and says it will not fix the missing `DB_PASSWORD` | `Command(resume=...)`; the gate exists because the "obvious" remediation is often wrong |
| 7. LangSmith | Trace tree per run; experiment with 3 scores per example | Observability + evals are how you get from demo to production |

## Honest scope: lab shortcuts vs. what I'd do for a customer

| Here (lab, tonight) | Production recommendation |
|---|---|
| Hand-written FastAPI server | **LangSmith Deployment** (self-hosted or hybrid on the customer's K8s): task queue, background runs, streaming, double-texting, cron, Studio. I hand-rolled it to understand what that runtime gives you |
| Code in ConfigMap + pip in initContainer | Image built in CI, scanned, signed, pushed to Harbor; air-gap mirror for regulated customers |
| Single Postgres StatefulSet | CloudNativePG (HA, PITR to S3) or managed Postgres; PgBouncer; sized for checkpoint write rate |
| Egress `443` to anywhere | Cilium `toFQDNs` / egress gateway pinned to the LLM and LangSmith endpoints |
| One write tool, one approval | Per-tool policy, scoped short-lived credentials, approvals in Slack/UI, audit via traces |
| 5 hand-written eval examples | Dataset grown from production traces, LLM-as-judge for answer quality, online evals, run in CI before prompt/model changes |
| Deployed on the Harvester cluster itself | A downstream RKE2 guest cluster. Harvester's own cluster is for the HCI stack, not app workloads |

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| Agent pod stuck in `Init` | initContainer can't reach PyPI. Check `kubectl -n agent-demo logs deploy/cluster-ops-agent -c deps`; allow egress or use the Dockerfile + Harbor |
| `agent-db` PVC `Pending` | No default StorageClass: `kubectl get sc`; add `storageClassName: harvester-longhorn` (or `longhorn`) to the claim |
| Tool errors mention `timeout` to `10.x.x.1` | NetworkPolicy blocking the apiserver: confirm the apiserver port with `kubectl get ep kubernetes` and add it to `agent-egress` |
| `ErrImagePull` | Cluster can't reach Docker Hub; mirror `python:3.12-slim`, `postgres:16.15-alpine3.24`, `nginx`, `busybox` via Harbor |
| 401 from the LLM or LangSmith | Re-export the key and rerun `deploy.sh` (it updates the `agent-llm` secret and restarts the pod) |

## Continuous delivery with Rancher Fleet (`fleet/`)

Rancher Fleet watches this repo and keeps both deployments in sync with `main`, reverting manual drift.

| GitRepo (on Rancher local) | Workspace | Path | Target | Bundle contents |
|---|---|---|---|---|
| `langchain-lab-pilot` | `fleet-local` | `fleet/aiops-pilot` | Rancher local cluster | AI-ops pilot: RBAC + RoleTemplate, MCP NetworkPolicy, Postgres, agent |
| `langchain-lab-demo` | `fleet-default` | `fleet/demo` | harvester-01 (`c-j45lr`) | Interview demo: agent, Postgres, `web` |
| (same GitRepo, 2nd path) | `fleet-default` | `fleet/demo-faults` | harvester-01 | The deliberately broken `payments-api` (NotReady by design) |

- **What is in Git**: `fleet/<bundle>/manifests.yaml` is **generated** by `scripts/render_fleet.py` from `k8s/`,
  `app/` (as ConfigMap `agent-code`) and the non-secret settings in `fleet/render.yaml` (ConfigMap `agent-config`:
  model, toolsets, pilot mode/interval, LangSmith project). A checksum of code + config on the pod template makes
  every merged change roll the agent. CI fails if the generated bundles are stale (`render_fleet.py --check`).
- **What is not in Git**: keys and tokens live in Secret `agent-secrets` (+ `agent-db`, `appco-mcp-auth`), created
  once per cluster by `scripts/bootstrap-fleet-secrets.sh <namespace>` (copied from the old script-managed Secret,
  never decoded, or from `.env`). Rotate a key by re-running it.
- **Repo access**: a read-only SSH deploy key scoped to this repo (`scripts/setup-fleet.sh`; private key only in
  Secret `langchain-lab-git` in `fleet-local`/`fleet-default`), cloned over **SSH port 443** (`ssh.github.com`):
  port 22 timed out intermittently in this lab - the pilot caught it as a `gitrepo_failing` incident.
- **Broken on purpose**: `demo-faults` stays NotReady because `payments-api` never becomes Available (Fleet counts
  available replicas; `ignore.conditions` cannot hide that). It carries the bundle label
  `aiops.lab/expected-unhealthy=true`, which the pilot's detectors honour, so the demo bundle and the pilot's
  incident list reflect real health only.
- **Drift**: `correctDrift` is on; `fleet.yaml` `comparePatches` ignore `restartedAt`, so an approved restart by
  the agent (or `demo.sh`) is not reverted. `helm.takeOwnership` adopted the resources first created by the scripts.
- The pilot's own `gitrepo_failing` / `bundle_not_ready` detectors watch these GitRepos too.

Change flow: edit code/manifests/`fleet/render.yaml` -> `python langgraph-k8s-demo/scripts/render_fleet.py` ->
PR (CI checks) -> merge -> Fleet deploys within ~1 min. The deploy scripts remain for clusters not under Fleet.

## CI and security scanning (`.github/workflows/ci.yml`)

Runs on every PR and push to `main`, weekly (new CVEs appear without code changes) and on demand.
Actions are pinned to commit SHAs; scanners are downloaded from their releases and SHA-256-verified.

| Job | Checks | Gate |
|---|---|---|
| lint | `ruff` (E9, F, B), `shellcheck -S warning` (SC1090 excluded: sourcing `.env`), `bash -n` | fail |
| test | `pytest tests/` (policy, approval/reject/policy-block flow, helpers - no cluster/LLM) + `tests_offline.py` against a Postgres service | fail |
| manifests | `kubeconform -strict` on `k8s/**` (Rancher RoleTemplate skipped: no public schema) | fail |
| secrets | `gitleaks` over full history, default rules + Rancher token rule (`.gitleaks.toml`) | fail |
| cve (deps) | `pip-audit -r requirements.txt` | fail on any known CVE |
| cve (images) | Trivy on the built agent image; third-party images from `k8s/` and scripts; `trivy config` misconfig scan | agent image: fail on fixable CRITICAL; others: report (job summary + `trivy-reports` artifact) |

Image CVE status (Trivy, fixable HIGH/CRITICAL, 2026-10-01): `nginx:1.30.5-alpine` 0/1, `curlimages/curl:8.22.0`
0/0, `busybox:1.36` 0/0, litellm `main-stable@sha256:df15400b...` 1 CRITICAL (PyJWT) / 9 HIGH, `python:3.12-slim`
0/7, `postgres:16.15-alpine3.24` 1/21. **Known exception:** the postgres CRITICAL is in the Go standard library
compiled into `gosu`, shipped in every official postgres tag (alpine and debian alike); it is fixed upstream when
the image is rebuilt with a patched Go. Production alternative: CloudNativePG or the SUSE Application Collection
PostgreSQL image (hardened, SUSE-supported; needs an AppCo pull secret).

Dependabot (`.github/dependabot.yml`) opens weekly PRs for pip, the Docker base image and Actions.
On Dependabot PRs that touch `requirements.txt`, `.github/workflows/dependabot-render.yml` re-renders the Fleet
bundles, commits them to the PR branch and dispatches CI for that commit, so every dependency PR is deployable as-is.
Run locally: `pip install ruff pytest pip-audit && ruff check --select E9,F,B --line-length 130 . && pytest -q tests && pip-audit -r requirements.txt`.

## Offline test (no cluster, no LLM)

```bash
pip install -r requirements.txt
DATABASE_URL=postgresql://user:pass@localhost:5432/agent K8S_MOCK=1 python -m tests_offline
```
Scripts a fake LLM, mocks the K8s API, and asserts: tool routing → interrupt → full process
restart → state recovered from Postgres → resume executes the write.
