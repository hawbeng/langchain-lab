#!/usr/bin/env bash
# Deploy the agent as a Rancher Manager AI-ops assistant into Rancher's local cluster.
# Same code and graph as the demo, with TOOLSETS=rancher and least-privilege RBAC
# (k8s/rancher/10-rbac.yaml). Postgres/agent/NetworkPolicy manifests are reused with the
# namespace switched to rancher-aiops.
#
#   KUBECONFIG=~/.kube/rancher-local.yaml ./scripts/deploy-rancher.sh
#
# Model and keys come from .env (or ENV_FILE), exactly as for scripts/deploy.sh. Pilot settings:
#   AIOPS_MODE=propose|observe (propose)   AIOPS_SWEEP_SECONDS (300)   AIOPS_MONITOR=1|0 (1)
#   AIOPS_RANCHER_TOKEN  API token of the restricted "aiops-responder" Rancher user (enables the
#                        downstream and rancher_mcp toolsets).
#   SUSE Application Collection MCP (appco toolset) is enabled automatically when Rancher's AI agent
#   has it configured: its basic-auth Secret is copied into the namespace (values never printed). NEVER an admin token. Rancher URL + CA come from KUBECONFIG.
set -euo pipefail
cd "$(dirname "$0")/.."
ENV_FILE="${ENV_FILE:-.env}"
if [[ -f "$ENV_FILE" ]]; then set -a; . "./$ENV_FILE"; set +a; fi
: "${MODEL:?set MODEL in $ENV_FILE}"
NS=rancher-aiops

echo "==> Context: $(kubectl config current-context)"
kubectl get crd clusters.management.cattle.io >/dev/null 2>&1 \
  || { echo "This is not Rancher's local cluster (no management.cattle.io CRDs)."; exit 1; }

kubectl apply -f k8s/rancher/10-rbac.yaml -f k8s/rancher/20-roletemplate.yaml

# Dashboard token: generated once, kept across redeploys.
DASHBOARD_TOKEN=$(kubectl -n $NS get secret agent-llm -o jsonpath='{.data.DASHBOARD_TOKEN}' 2>/dev/null | base64 --decode || true)
[[ -n "$DASHBOARD_TOKEN" ]] || DASHBOARD_TOKEN=$(openssl rand -hex 16 2>/dev/null || python3 -c "import secrets; print(secrets.token_hex(16))")
TOOLSETS=rancher

# Application Collection MCP: reuse the credentials already configured for Rancher's AppCo agent.
APPCO_SECRET=$(kubectl -n cattle-ai-agent-system get aiagentconfigs.ai.cattle.io -o \
  jsonpath='{range .items[?(@.spec.mcpURL=="https://mcp.apps.rancher.io")]}{.spec.authenticationSecret}{end}' 2>/dev/null || true)
if [[ -n "$APPCO_SECRET" ]]; then
  kubectl -n cattle-ai-agent-system get secret "$APPCO_SECRET" -o json | python3 scripts/copy_secret.py appco-mcp-auth $NS \
    | kubectl apply -f - >/dev/null
  TOOLSETS=rancher,appco
fi

if ! kubectl -n $NS get secret agent-db >/dev/null 2>&1; then
  kubectl -n $NS create secret generic agent-db \
    --from-literal=password="$(openssl rand -hex 16 2>/dev/null || python3 -c "import secrets; print(secrets.token_hex(16))")"
fi
if [[ -n "${AIOPS_RANCHER_TOKEN:-}" ]]; then
  TOOLSETS=$TOOLSETS,downstream,rancher_mcp
  server=$(kubectl config view --minify --raw -o jsonpath='{.clusters[0].cluster.server}')
  RANCHER_URL="${RANCHER_URL:-${server%%/k8s/clusters/*}}"
  RANCHER_CA_PEM=$(kubectl config view --minify --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}' | base64 --decode || true)
fi
args=(--from-literal=MODEL="$MODEL" --from-literal=TOOLSETS="$TOOLSETS"
      --from-literal=AIOPS_MONITOR="${AIOPS_MONITOR:-1}" --from-literal=AIOPS_MODE="${AIOPS_MODE:-propose}"
      --from-literal=AIOPS_SWEEP_SECONDS="${AIOPS_SWEEP_SECONDS:-300}" --from-literal=DASHBOARD_TOKEN="$DASHBOARD_TOKEN"
      --from-literal=LANGSMITH_PROJECT="${RANCHER_LANGSMITH_PROJECT:-rancher-aiops}"
      --from-literal=LANGSMITH_ENDPOINT="${LANGSMITH_ENDPOINT:-https://api.smith.langchain.com}")
[[ -n "${GOOGLE_API_KEY:-}" ]]    && args+=(--from-literal=GOOGLE_API_KEY="$GOOGLE_API_KEY")
[[ -n "${OPENAI_API_KEY:-}" ]]    && args+=(--from-literal=OPENAI_API_KEY="$OPENAI_API_KEY")
[[ -n "${ANTHROPIC_API_KEY:-}" ]] && args+=(--from-literal=ANTHROPIC_API_KEY="$ANTHROPIC_API_KEY")
[[ -n "${OPENAI_BASE_URL:-}" ]]   && args+=(--from-literal=OPENAI_BASE_URL="$OPENAI_BASE_URL")
[[ -n "${SYSTEM_PROMPT_EXTRA:-}" ]] && args+=(--from-literal=SYSTEM_PROMPT_EXTRA="$SYSTEM_PROMPT_EXTRA")
if [[ "$TOOLSETS" == *downstream* ]]; then
  args+=(--from-literal=RANCHER_URL="$RANCHER_URL" --from-literal=RANCHER_TOKEN="$AIOPS_RANCHER_TOKEN")
  [[ -n "${RANCHER_CA_PEM:-}" ]] && args+=(--from-literal=RANCHER_CA_PEM="$RANCHER_CA_PEM")
fi
if [[ -n "${LANGSMITH_API_KEY:-}" ]]; then
  args+=(--from-literal=LANGSMITH_API_KEY="$LANGSMITH_API_KEY" --from-literal=LANGSMITH_TRACING=true)
fi
kubectl -n $NS create secret generic agent-llm "${args[@]}" --dry-run=client -o yaml | kubectl apply -f -

kubectl -n $NS create configmap agent-code --from-file=app/ --dry-run=client -o yaml | kubectl apply -f -
kubectl -n $NS create configmap agent-reqs --from-file=requirements.txt --dry-run=client -o yaml | kubectl apply -f -

for f in k8s/20-postgres.yaml k8s/40-networkpolicy.yaml k8s/30-agent.yaml; do
  sed "s/namespace: agent-demo/namespace: $NS/" "$f" | kubectl apply -f -
done
kubectl apply -f k8s/rancher/30-mcp-networkpolicy.yaml
kubectl -n $NS rollout status statefulset/agent-db --timeout=300s
kubectl -n $NS rollout restart deployment/cluster-ops-agent >/dev/null   # pick up code/secret changes
kubectl -n $NS rollout status deployment/cluster-ops-agent --timeout=300s

echo
echo "==> Rancher AI-ops pilot deployed in $NS (toolsets=$TOOLSETS, mode=${AIOPS_MODE:-propose})"
echo "    Dashboard: kubectl -n $NS port-forward svc/cluster-ops-agent 8001:80  ->  http://127.0.0.1:8001/"
echo "    Token:     kubectl -n $NS get secret agent-llm -o jsonpath='{.data.DASHBOARD_TOKEN}' | base64 --decode"
[[ "$TOOLSETS" == *downstream* ]] || echo "    Downstream drill-down is off: set AIOPS_RANCHER_TOKEN (see README, 'Pilot')."
echo "    Chat demo: ./scripts/demo-rancher.sh"
