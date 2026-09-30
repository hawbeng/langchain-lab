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
| `get_fleet_status` | GitRepos, bundles, Fleet clusters | GitOps health; flags STALE agents whose "ready" can't be trusted |
| `rancher_system_health` | server-version, `cattle-*` pods | Is Rancher itself healthy; restart reasons |
| `search_rancher_logs` | Rancher server logs | Evidence; repeats collapsed (9k lines -> 3), secrets redacted |
| `fleet_force_redeploy` **(write)** | patch GitRepo `forceSyncGeneration` | Approval-gated re-sync |

```bash
export KUBECONFIG=~/.kube/rancher-local.yaml     # Rancher "local" cluster kubeconfig
./scripts/deploy-rancher.sh                      # ns rancher-aiops, least-privilege RBAC, Postgres, agent
./scripts/demo-rancher.sh                        # 7 steps: fleet health -> root cause -> stale GitOps -> ...
EVAL_SUITE=rancher AGENT_URL=http://127.0.0.1:8001 python evals/run_eval.py   # with port-forward 8001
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
| `ErrImagePull` | Cluster can't reach Docker Hub; mirror `python:3.12-slim`, `postgres:16-alpine`, `nginx`, `busybox` via Harbor |
| 401 from the LLM or LangSmith | Re-export the key and rerun `deploy.sh` (it updates the `agent-llm` secret and restarts the pod) |

## Offline test (no cluster, no LLM)

```bash
pip install -r requirements.txt
DATABASE_URL=postgresql://user:pass@localhost:5432/agent K8S_MOCK=1 python -m tests_offline
```
Scripts a fake LLM, mocks the K8s API, and asserts: tool routing → interrupt → full process
restart → state recovered from Postgres → resume executes the write.
